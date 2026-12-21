"""Already-executed account fills enter the reference ledger without an entry effect."""
from copy import deepcopy
from decimal import Decimal as D
import hashlib

from .trading_time import stamp
from .prices import align, decimal, is_etf, product_for, targets
from .position_accounting import average, entries, find_cycle, new_cycle, allocate_entry, allocate_close, is_credit, position_key


def credit_entry_condition(fill):
    order_class, side = fill.get('order_class'), fill.get('side')
    if (order_class, side) in (('7', 'B'), ('8', 'S')):
        return 'MARGIN_DayTrade' if side == 'B' else 'SHORT_DayTrade'
    # Other report codes need the order's typed condition. The report code and
    # SDK order condition are separate namespaces.
    condition = fill.get('credit_order_condition')
    if (order_class, side) == ('3', 'B') and condition in ('MARGIN', 'MARGIN_DayTrade'):
        return 'MARGIN_DayTrade'
    if (order_class, side) == ('4', 'S') and condition in ('SHORT_SELLING', 'SHORT_DayTrade'):
        return 'SHORT_DayTrade'
    return None


def classify_credit_fills(reports, previous):
    conditions = {}
    for row in reports['trades']:
        if row['lot'] == 'Common' and row['broker_id']:
            key = row['broker_id'], row['symbol'], row['side'], row['day']
            conditions.setdefault(key, set()).add(row['condition'])
    fills = []
    for fill in reports['fills']:
        if (fill.get('order_class'), fill['side']) in (('3', 'B'), ('4', 'S')):
            side = 'Buy' if fill['side'] == 'B' else 'Sell'
            key = fill['broker_id'], fill['symbol'], side, fill['day']
            evidence = conditions.get(key, set())
            old = previous.get(fill['broker_id'] + ':' + fill['id'], {}).get('fill', {})
            if len(evidence) == 1:
                candidate = dict(fill, credit_order_condition=next(iter(evidence)))
                if credit_entry_condition(candidate):
                    fill = candidate
            elif not evidence and old.get('credit_order_condition') and all(
                    fill.get(k) == v for k, v in old.items() if k != 'credit_order_condition'):
                fill = dict(fill, credit_order_condition=old['credit_order_condition'])
        fills.append(fill)
    return fills


def credit_report_balances(fills, day, *, require_verified_offsets=True):
    """Report typed balances. Broker exits must also rule out unverified offsets."""
    balances, observed, conflicts = {}, {}, set()
    unclassified = set()
    for fill in fills:
        if fill['day'] != day:
            continue
        condition = credit_entry_condition(fill)
        if require_verified_offsets and not condition and fill.get('order_class') not in ('0', '9'):
            # Inspect before deduplication. A later copy can remove or contradict
            # the only evidence that an execution was a separate cash trade.
            unclassified.add(fill['symbol'])
            if fill.get('order_class') in ('3', '4', '7', '8'):
                conflicts.add(fill['symbol'])
        identity = fill['broker_id'], fill['id']
        prior = observed.get(identity)
        if prior is not None:
            if prior != fill and (credit_entry_condition(prior) or credit_entry_condition(fill)):
                conflicts.update((prior['symbol'], fill['symbol']))
            continue
        observed[identity] = fill
        if condition:
            key = position_key(fill['symbol'], credit=True)
            balances[key] = balances.get(key, 0) + fill['shares'] * (1 if fill['side'] == 'B' else -1)
    # Missing or unknown classes cannot offset a verified credit balance
    # safely. Preserve legacy cash-only books and independent symbols.
    conflicts.update(s for s in unclassified if position_key(s, credit=True) in balances)
    return balances, conflicts


def adopt_fill(state, event):
    fill = event['fill']
    order_class = fill.get('order_class')
    credit_condition = credit_entry_condition(fill) if event.get('broker_scope') else None
    credit = credit_condition is not None
    if order_class not in (None, '0', '9') and not credit:
        raise ValueError('外部成交交易別或買賣方向不在本模式的納管範圍')
    fields = ('id', 'broker_id', 'symbol', 'side', 'shares', 'price', 'day')
    identity = {k: fill[k] for k in fields}
    if 'order_class' in fill:
        identity['order_class'] = fill['order_class']
    if 'credit_order_condition' in fill:
        identity['credit_order_condition'] = fill['credit_order_condition']
    seen = state.get('external_imports', {})
    for record in seen.values():
        prior = record['fill']
        if prior['broker_id'] == fill['broker_id'] and prior['day'] == fill['day'] and (
                (prior['symbol'], prior['side']) != (fill['symbol'], fill['side'])
                or bool(credit_entry_condition(prior)) != credit):
            raise ValueError('同一外部原單的商品、方向或交易別衝突')
    key = fill['broker_id'] + ':' + fill['id']
    if key in seen:
        if any(identity.get(k) != v for k, v in seen[key]['fill'].items()):
            raise ValueError('同一外部成交識別的內容衝突')
        return deepcopy(state), [], None
    now = stamp(event['at'])
    if state['now'] and now < stamp(state['now']):
        raise ValueError('外部成交收件時間倒退')
    if fill['day'] != now.strftime('%Y%m%d') or state['day'] != now.date().isoformat():
        raise ValueError('只納入當日成交')
    qty = fill['shares']
    price = decimal(fill['price'])
    if type(qty) is not int or qty <= 0 or qty % 1000 or fill['side'] not in ('B', 'S'):
        raise ValueError('外部成交須為已確認的一般整股買賣')
    contract = state['contracts'].get(fill['symbol'])
    if (not contract or not product_for(fill['symbol']) or contract.get('product') != product_for(fill['symbol'])
            or not contract.get('daytrade')):
        raise ValueError('外部成交商品尚未具備股票或 ETF 當沖參考資料')
    if is_etf(fill['symbol']) and contract.get('etf_basis') not in ('verified', 'TSECreditInfo'):
        raise ValueError('ETF 幣別或每張單位數待券商確認，暫停自動出場')
    if is_etf(fill['symbol']) and align(price, True, now.date(), symbol=fill['symbol']) != price:
        raise ValueError('外部成交價格不符合 ETF 跳動檔位')
    if not D(contract['low']) <= price <= D(contract['high']):
        raise ValueError('外部成交價格與當日參考資料不符')
    s, commands = deepcopy(state), []
    s['now'] = now.isoformat()
    if event.get('broker_scope'):
        s.setdefault('symbol_holds', {})[fill['symbol']] = '外部成交與庫存待核對'
    else:
        s.update(frozen=True, phase='RECONCILE')

    def cancel(order_key):
        if not order_key:
            return
        order = s['orders'][order_key]
        if (order['terminal'] and order['filled'] == order['terminal_filled']) or order['cancel_pending']:
            return
        if not order['broker_id']:
            order['want_cancel'] = True
            return
        order.update(cancel_pending=True, since=now.isoformat())
        s['seq'] += 1
        commands.append(dict(id='cmd-' + str(s['seq']), kind='CANCEL', at=now.isoformat(),
                             order=order_key, order_id=order['broker_id'], unit=order['unit']))

    side = 'LONG' if fill['side'] == 'B' else 'SHORT'
    left, offsets = qty, []
    inventory_shares = 0
    if event.get('broker_scope') and not credit and side == 'SHORT' and order_class != '9':
        if fill.get('order_class') != '0':
            raise ValueError('賣出成交缺少可辨識的現股交易別')
        old_shares = max(0, event.get('protected_inventory', 0))
        strategy_shares = sum(u['opened'] - u['closed'] for u in s['units'].values()
                              if u['symbol'] == fill['symbol'] and u['side'] == 'LONG' and not is_credit(u))
        if qty > old_shares + strategy_shares:
            raise ValueError('普通現股賣出超過可歸屬的庫存與策略部位')
        if old_shares and strategy_shares and qty < old_shares + strategy_shares:
            raise ValueError('普通現股賣出可能屬於既有庫存或策略部位，需核對歸屬')
        inventory_shares = min(old_shares, qty)
        left -= inventory_shares
    # Insertion order is the persisted entry/FIFO order, never current display order.
    for unit in s['units'].values():
        if unit['symbol'] != fill['symbol'] or is_credit(unit) != credit or unit['side'] == side or not left:
            continue
        close = min(left, unit['opened'] - unit['closed'])
        if close <= 0:
            continue
        allocate_close(unit, close)
        unit['external_closed'] = unit.get('external_closed', 0) + close
        unit['external_exit_value'] = str(D(unit.get('external_exit_value', '0')) + price * close)
        unit['dirty'] = True
        unit['state'] = 'EXTERNAL_RECONCILE'
        order = s['orders'].get(unit['exit'], {})
        if order.get('purpose') not in ('MARKET_ROD', 'EXTREME') or order['qty'] - order['filled'] > unit['opened'] - unit['closed']:
            cancel(unit['exit'])
        # A still-working entry must not refill a position the user just closed elsewhere.
        for entry in entries(unit):cancel(entry)
        offsets.append(dict(ticket=unit['ticket'], shares=close))
        left -= close
    entry_key = None
    if left:
        unit = find_cycle(s, fill['symbol'], side, credit=credit)
        if unit is None:
            if credit:
                entry_cond = credit_condition
                exit_cond = 'SHORT_DayTrade' if side == 'LONG' else 'MARGIN_DayTrade'
            else:
                entry_cond = 'CASH' if side == 'LONG' else 'CASH_SELLING'
                exit_cond = 'CASH'
            template = dict(symbol=fill['symbol'], side=side, low=contract['low'], high=contract['high'],
                            entry_cond=entry_cond, exit_cond=exit_cond)
            unit = new_cycle(s, template, fill['day'] + ':' + key)
            unit['entry_order_class'] = fill.get('order_class')
        digest = hashlib.sha256((unit['ticket'] + ':' + fill['broker_id']).encode()).hexdigest()[:20]
        entry_key = 'external-entry-' + digest
        order = s['orders'].get(entry_key)
        if order is None:
            order = dict(unit=unit['ticket'], broker_id=fill['broker_id'], qty=0, filled=0,
                         purpose='ENTRY', terminal='FILLED', terminal_filled=0,
                         cancel_pending=False, want_cancel=False, since=now.isoformat(), external=True)
            s['orders'][entry_key] = order
        allocate_entry(unit, entry_key, fill['id'], left, price, origin='external', at=event['at'])
        unit['entry_id'] = unit['entry_id'] or fill['broker_id']
        unit['source_orders'] = sorted(set(unit.get('source_orders', []) + [fill['broker_id']]))
        unit['reserved'] = str(D(unit['reserved']) + price * left)
        unit['dirty'] = True
        unit['state'] = 'EXTERNAL_RECONCILE'
        order = s['orders'][entry_key]
        order.update(qty=order['qty'] + left, filled=order['filled'] + left,
                     terminal_filled=order['filled'] + left)
        unit['tp'], unit['sl'] = map(str, targets(average(unit), side,
                                                   s['config'], D(unit['low']), D(unit['high']), now.date(), symbol=fill['symbol']))
        from .position_engine import closing_intent
        timed_exit = closing_intent(now.time().replace(tzinfo=None), s['config'])
        if timed_exit and unit['intent'] != 'MANUAL':
            unit['intent'] = timed_exit
        s['used'] = str(D(s['used']) + price * left)
        # A new partial execution changes the quantity protected by a resting exit.
        if s['orders'].get(unit['exit'], {}).get('purpose') not in ('MARKET_ROD', 'EXTREME'):
            cancel(unit['exit'])
    s.setdefault('external_imports', {})[key] = dict(fill=identity, offsets=offsets,
                                                  opened=left, entry=entry_key, at=event['at'],
                                                  inventory_shares=inventory_shares)
    return s, commands, entry_key
