"""Workbench event handling and projection of position protections."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal as D

from .position_engine import invalidate_exit_quotes, reduce as base_reduce, revoke_unsubmitted_stop
from .position_accounting import average, upgrade, allocate_close
from .order_options import contract_for_day
from .prices import guard_ticks, limit_guard, targets


def protection(unit, config, day=None, *, contract=None, available=True):
    if not unit['opened']:
        return None
    ticks = guard_ticks(config)
    long = unit['side'] == 'LONG'
    low, high = D(unit['low']), D(unit['high'])
    _, stop = targets(average(unit), unit['side'], config, low, high, day, symbol=unit.get('symbol'))
    reference = contract or unit
    guard = limit_guard(D(reference['low']), D(reference['high']), long, ticks, day, symbol=unit.get('symbol')) if available else None
    if guard is None:
        return dict(net_stop=str(stop), limit_guard=None, effective_stop=str(stop), ticks=ticks,
                    unavailable='無法以當日漲跌停計算設定檔數的保護價')
    effective = max(stop, guard) if long else min(stop, guard)
    return dict(net_stop=str(stop), limit_guard=str(guard), effective_stop=str(effective), ticks=ticks)


def project_protection(state, event):
    day = state['day']
    for unit in state['units'].values():
        contract = state['contracts'].get(unit['symbol'])
        available = (not event.get('live_quotes')
                     or (day is not None and contract_for_day(contract, day, exit_only=True)))
        rule = protection(unit, state['config'], day, contract=contract, available=available)
        if rule:
            unit['sl'], unit['protection'] = rule['net_stop'], rule


def reduce(state, event):
    if event['type'] == 'DISMISS_POSITION':
        updated = deepcopy(state)
        review = event['review']
        unit = updated['units'][review['ticket']]
        if (not event.get('broker_scope') or event.get('simulate_exits') or unit['exit']
                or updated['day'] != review['day'] or unit['opened'] != review['opened']
                or unit['opened'] - unit['closed'] != review['shares'] or review['shares'] <= 0):
            raise ValueError('無法確認原部位，保留原有監控狀態')
        unit.update(intent='MANUAL', state='MANUAL_REVIEW', control_hold_id=event['id'],
                    last_intervention=dict(control_id=event['id'], at=event['at'], stopped=True),
                    dismissal=dict(review, at=event['at']))
        unit.pop('manual_scope_change', None)
        updated['now'] = event['at']
        return updated, []
    if event['type'] in ('BOOK_REBUILT', 'BOOK_RESUMED'):
        prepared = deepcopy(state)
        if event['type'] == 'BOOK_REBUILT':
            prepared['book_recovery'] = dict(event['review'], pending=True, rebuilt_at=event['at'])
            # Replaying today's fills must never free a previously reserved daily budget.
            prepared['used'] = str(max(D(state['used']), D(event['used_floor'])))
        else:
            prepared['book_recovery'].update(pending=False, resumed_at=event['at'])
        prepared.update(now=event['at'], frozen=True, phase='RECONCILE')
        invalidate_exit_quotes(prepared)
        return prepared, []
    if event['type'] == 'POSITION_POLICY':
        return upgrade(state, event)
    if event['type'] == 'MANUAL_CLOSE':
        updated = deepcopy(state)
        known = updated.setdefault('manual_closed_ids', [])
        if event['execution_id'] in known:return updated, []
        unit = updated['units'][event['ticket']]
        if not 0 < event['shares'] <= unit['opened'] - unit['closed']:
            raise ValueError('人工成交超過可歸屬部位')
        allocate_close(unit, event['shares'])
        known.append(event['execution_id'])
        return updated, []
    if event['type'] == 'RECHECK_REQUIRED':
        prepared = deepcopy(state)
        prepared['now'] = event['at']
        if event.get('broker_scope') and event.get('symbol'):
            prepared.setdefault('symbol_holds', {})[event['symbol']] = event['reason']
        else:
            prepared.update(frozen=True, phase='RECONCILE')
        if event.get('clear_quotes'):
            invalidate_exit_quotes(prepared)
        return prepared, []
    if event['type'] == 'LOCAL_WITHDRAW':
        prepared = deepcopy(state)
        order = prepared['orders'][event['order']]
        if order['broker_id'] or order['filled'] or order['terminal']:
            raise ValueError('只有尚未送出的空白委託可在本機撤回')
        order['cancel_pending'] = True
        order['local_withdraw'] = True
        if order.get('quote_revoked') and order['purpose'] in ('STOP_ROD', 'MARKET_ROD', 'EXTREME', 'IOC'):
            unit = prepared['units'][order['unit']]
            if unit.get('exit') == event['order']:
                revoke_unsubmitted_stop(unit)
        if event.get('wait_for_trade'):
            prepared['quotes'].pop(prepared['units'][order['unit']]['symbol'], None)
        market_status = event.get('market_status')
        if market_status:
            symbol = prepared['units'][order['unit']]['symbol']
            market = prepared.setdefault('exit_market', {})
            prior = market.get(symbol)
            if not prior or datetime.fromisoformat(market_status['at']) >= datetime.fromisoformat(prior['at']):
                market[symbol] = market_status
        return base_reduce(prepared, dict(event, type='TERMINAL', status='CANCELLED', cumulative_filled=0))
    if event['type'] in ('ORDER_CONTROL_REQUEST', 'ORDER_CONTROL_RESULT'):
        from .order_control import apply_control
        return apply_control(state, event)
    if event['type'] == 'EXTERNAL_FILL':
        from .external_positions import adopt_fill
        updated, commands, _ = adopt_fill(state, event)
        project_protection(updated, event)
        return updated, commands
    if event['type'] == 'REEVALUATE':
        updated, commands = deepcopy(state), []
        if updated['frozen']:
            return updated, commands
        now = datetime.fromisoformat(event['at'])
        for symbol in event['symbols']:
            quote = updated['quotes'].get(symbol)
            if not quote or not 0 <= (now - datetime.fromisoformat(quote['at'])).total_seconds() <= updated['config']['stale_seconds']:
                continue
            # Evaluate a retained true trade, preserving its original source time.
            # The journal records REEVALUATE, not a second accepted market trade.
            evaluation = dict(event, type='QUOTE', symbol=symbol, mode='COMMON', indicative=False,
                              source_at=quote['at'], retained_trade=True,
                              **{k: v for k, v in quote.items() if k not in ('at', 'recorded_at')})
            evaluation['recorded_at'] = quote.get('recorded_at', quote['at'])
            updated, emitted = reduce(updated, evaluation)
            commands.extend(emitted)
        return updated, commands
    prepared = state
    if event['type'] == 'QUOTE':
        prepared = deepcopy(state)
        old = prepared['quotes'].get(event['symbol'])
        if old and event['source_at'] == old['at']:
            # Distinct receive events may share a source timestamp. Preserve the real source time.
            old['at'] = (datetime.fromisoformat(old['at']) - timedelta(microseconds=1)).isoformat()
    base_event = event
    if event['type'] == 'MANUAL_OPEN' and event.get('price_type') == 'MKT':
        base_event = dict(event, price=event['risk_price'])
    updated, commands = base_reduce(prepared, base_event)
    if event['type'] == 'MANUAL_OPEN':
        spec = dict(price_type=event.get('price_type', 'LMT'), tif=event.get('tif', 'ROD'))
        if event.get('paper_fill') and not event.get('broker_scope'):
            spec['paper_fill'] = True
        ticket = updated.get('open_requests', {}).get(event['ticket'], event['ticket'])
        unit = updated['units'][ticket]
        unit['entry_spec'] = spec
        if spec['price_type'] == 'MKT':
            original_reservation = (D(unit['high']) if unit['side'] == 'SHORT' else D(base_event['price'])) * event['shares']
            extra = D(unit['high']) * event['shares'] - original_reservation
            used = D(updated['used']) + extra
            if used > D(updated['config']['daily_limit']):
                raise ValueError('每日累計開倉額度不足')
            unit['reserved'], updated['used'] = str(D(unit['reserved']) + extra), str(used)
        for command in commands:
            if command['kind'] == 'CREATE' and command['purpose'] == 'ENTRY':
                command.update(spec)
                command['price'] = event['price']
                updated['orders'][command['id']]['reserved'] = str((D(unit['high']) if unit['side'] == 'SHORT' or spec['price_type'] == 'MKT' else D(base_event['price'])) * event['shares'])
    for unit in updated['units'].values():
        if unit.get('manual_take_profit'):
            unit['tp'] = unit['manual_take_profit']
    project_protection(updated, event)
    return updated, commands
