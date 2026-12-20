"""Average-cost cycles retain native order identities and immutable fill allocations."""
from copy import deepcopy
from decimal import Decimal as D
import hashlib


def average(unit):
    remaining = unit['opened'] - unit.get('closed', 0)
    if remaining and 'cost_basis' in unit:
        return D(unit['cost_basis']) / remaining
    return D(unit['notional']) / unit['opened'] if unit['opened'] else D(0)


def entries(unit):
    return unit.get('entries', [unit['entry']] if unit.get('entry') else [])


def projected_cost(units, symbol, side, shares, price, *, credit=False):
    held = [u for u in units if u['symbol'] == symbol and u['side'] == side
            and is_credit(u) == credit and u['opened'] > u['closed']]
    quantity = shares + sum(u['opened'] - u['closed'] for u in held)
    basis = D(str(price)) * shares + sum((average(u) * (u['opened'] - u['closed']) for u in held), D(0))
    return basis / quantity, quantity, bool(held)


def active_order(order):
    return not (order['terminal'] and order['filled'] == order['terminal_filled'])


CREDIT_CONDITIONS = ('MARGIN_DayTrade', 'SHORT_DayTrade')


def is_credit(unit):
    return unit.get('entry_cond') in CREDIT_CONDITIONS


def trade_conditions(side, *, credit=False):
    if credit:
        return CREDIT_CONDITIONS if side == 'LONG' else CREDIT_CONDITIONS[::-1]
    return ('CASH' if side == 'LONG' else 'CASH_SELLING', 'CASH')


def position_key(symbol, *, credit=False):
    return symbol + ':credit' if credit else symbol


def find_cycle(state, symbol, side, *, credit=False):
    candidates = [u for u in state['units'].values() if u['symbol'] == symbol and u['side'] == side
                  and is_credit(u) == credit
                  and u['opened'] > u['closed'] and not u.get('simulated_exit')]
    if candidates:
        return candidates[0]
    return next((u for u in state['units'].values() if u['symbol'] == symbol and u['side'] == side
                 and is_credit(u) == credit
                 and not u['opened'] and any(active_order(state['orders'][k]) for k in entries(u))), None)


def new_cycle(state, template, identity):
    key = 'P-' + hashlib.sha256(identity.encode()).hexdigest()[:20]
    if key in state['units']:
        raise ValueError('持倉週期識別重複')
    unit = {k: template[k] for k in ('symbol', 'side', 'low', 'high', 'entry_cond', 'exit_cond')}
    unit.update(ticket=key, entry_id=None, opened=0, closed=0, notional='0', cost_basis='0',
                closed_basis='0', entry=None, entries=[], entry_fills=[], exit=None, intent='TP',
                state='ENTRY_PENDING', dirty=False, tp=None, sl=None, reserved='0', origin='external', source_orders=[])
    state['units'][key] = unit
    return unit


def allocate_entry(unit, key, execution_id, shares, price, *, origin, at):
    unit.setdefault('cost_basis', str(average(unit) * (unit['opened'] - unit['closed'])))
    unit.setdefault('closed_basis', str(average(unit) * unit['closed']))
    unit.setdefault('entry_fills', []).append(dict(order=key, id=execution_id, shares=shares,
                                                  price=str(price), at=at, origin=origin))
    unit.setdefault('entries', entries(unit))
    if key not in unit['entries']:
        unit['entries'].append(key)
    unit['entry'] = unit.get('entry') or key
    if unit.get('control_hold_id') and unit.get('last_intervention', {}).get('stopped'):
        # A settled stop protects the original residual. One averaged ticket
        # cannot automatically sell only the new lots. Flag the combined risk.
        unit.setdefault('manual_scope_change', dict(
            at=at, opened_before=unit['opened'], residual_before=unit['opened'] - unit['closed'],
            control_id=unit['control_hold_id']))
    unit['opened'] += shares
    value = D(str(price)) * shares
    unit['notional'] = str(D(unit['notional']) + value)
    unit['cost_basis'] = str(D(unit['cost_basis']) + value)
    unit['dirty'] = True
    unit.pop('manual_take_profit', None)  # An actual scale-in recalculates this cycle's targets.
    unit.pop('take_profit_trigger', None)
    origins = {r['origin'] for r in unit['entry_fills']}
    unit['origin'] = 'mixed' if len(origins) > 1 else next(iter(origins))


def allocate_close(unit, shares):
    cost = average(unit) * shares
    unit['cost_basis'] = str(D(unit.get('cost_basis', str(average(unit) * (unit['opened'] - unit['closed'])))) - cost)
    unit['closed_basis'] = str(D(unit.get('closed_basis', str(average(unit) * unit['closed']))) + cost)
    unit['closed'] += shares
    if unit['closed'] == unit['opened']:
        unit['cost_basis'] = '0'


def upgrade(state, event):
    s = deepcopy(state)
    if s.get('position_policy') == 'average-cycle-v1':
        return s, []
    for u in s['units'].values():
        u['entries'] = [k for k, o in s['orders'].items() if o['unit'] == u['ticket'] and o['purpose'] == 'ENTRY']
        allocations = []
        for key in u['entries']:
            total_qty = sum(s['orders'][k]['qty'] for k in u['entries'])
            s['orders'][key].setdefault('reserved', str(D(u['reserved']) * s['orders'][key]['qty'] / total_qty) if total_qty else '0')
            for fill in event['executions'].get(key, []):
                if key + ':' + fill['id'] in s['seen_fills'] or s['orders'][key].get('external'):
                    allocations.append(dict(order=key, id=fill['id'], shares=fill['shares'], price=fill['price'],
                                            at=fill.get('at', event['at']), origin='external' if s['orders'][key].get('external') else 'workbench'))
        if sum(r['shares'] for r in allocations) != u['opened']:
            raise ValueError('既有入場成交歸屬尚未齊備，不能改寫持倉成本')
        u['cost_basis'] = str(average(u) * (u['opened'] - u['closed']))
        u['closed_basis'] = str(average(u) * u['closed'])
        u['entry_fills'] = allocations
        u['source_orders'] = [s['orders'][k]['broker_id'] for k in u['entries'] if s['orders'][k].get('external')]
    grouped, commands = {}, []
    for ticket, u in list(s['units'].items()):
        if not u['opened'] or u['opened'] == u['closed']:
            continue
        key = (u['symbol'], u['side'])
        if key not in grouped:
            grouped[key] = u
            continue
        target = grouped[key]
        s.setdefault('legacy_units', {})[ticket] = deepcopy(u)
        for field in ('opened', 'closed', 'external_closed'):
            target[field] = target.get(field, 0) + u.get(field, 0)
        for field in ('notional', 'reserved', 'cost_basis', 'closed_basis', 'external_exit_value'):
            target[field] = str(D(target.get(field, '0')) + D(u.get(field, '0')))
        target['entries'].extend(u['entries']);target['entry_fills'].extend(u['entry_fills'])
        target['source_orders'] = sorted(set(target['source_orders'] + u['source_orders']))
        origins = {r['origin'] for r in target['entry_fills']}
        target['origin'] = 'mixed' if len(origins) > 1 else next(iter(origins))
        ranks = {'TP':0, 'STOP':1, 'EXTREME':2, 'FORCE':3, 'CLOSING':4, 'MANUAL':5}
        if ranks.get(u['intent'], 0) > ranks.get(target['intent'], 0):target['intent'] = u['intent']
        target.update(dirty=True, state='EXTERNAL_RECONCILE')
        target.pop('manual_take_profit', None)
        for order in s['orders'].values():
            if order['unit'] == ticket:order['unit'] = target['ticket']
        s.setdefault('position_aliases', {})[ticket] = target['ticket']
        del s['units'][ticket]
    for u in grouped.values():
        live = [k for k, o in s['orders'].items() if o['unit'] == u['ticket'] and o['purpose'] != 'ENTRY' and active_order(o)]
        if len(live) <= 1:continue
        for key in live:
            o = s['orders'][key]
            if o['cancel_pending']:continue
            if not o['broker_id']:o['want_cancel'] = True;continue
            o.update(cancel_pending=True, since=event['at']);s['seq'] += 1
            commands.append(dict(id='cmd-'+str(s['seq']), kind='CANCEL', at=event['at'], order=key,
                                 order_id=o['broker_id'], unit=u['ticket']))
    s['position_policy'] = 'average-cycle-v1'
    s['manual_closed_ids'] = list(event.get('manual_ids', []))
    return s, commands
