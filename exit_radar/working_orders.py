"""Selected-account order observations, separate from strategy position accounting."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json

from .trading_time import TZ


def historical_order(row, day):
    """Only proven terminal history is excluded from the current trading scope."""
    if row.get('terminal') not in ('FILLED', 'CANCELLED', 'REJECTED'):
        return False
    if (row.get('send_state') == 'not_sent' and not row.get('broker_id')
            and not row.get('executions')):
        return True
    dates = []
    at = row.get('command', {}).get('at')
    if at:
        try:
            timestamp = datetime.fromisoformat(at)
            if timestamp.tzinfo is None:
                return False
            dates.append(timestamp.astimezone(TZ).date().isoformat())
        except (TypeError, ValueError):
            return False
    for fill in row.get('executions', []):
        value = str(fill.get('id', '')).split(':')[0]
        if len(value) == 8 and value.isdigit():
            try:
                dates.append(datetime.strptime(value, '%Y%m%d').date().isoformat())
            except ValueError:
                return False
    return bool(dates) and all(value < day for value in dates)


def is_credit_order(condition):
    if condition in ('0', '9', 'CASH', 'CASH_SELLING'):
        return False
    if condition in ('3', '4', '7', '8', 'MARGIN', 'SHORT_SELLING', 'MARGIN_DayTrade', 'SHORT_DayTrade'):
        return True
    return None


def opposite_in_flight(rows, symbol, position_side, owned_ids, *, credit=False):
    opposite = 'S' if position_side == 'LONG' else 'B'
    return any(row['symbol'] == symbol and row['side'] == opposite and not row['terminal']
               and row['broker_id'] not in owned_ids and is_credit_order(row.get('condition')) in (credit, None)
               for row in rows)


def price_text(value):
    try:
        n = Decimal(str(value))
        return format(n.normalize(), 'f') if n.is_finite() and n > 0 else ''
    except InvalidOperation:
        return ''


def execution_average(executions, filled, *, symbol=None, side=None):
    """A display price requires a complete, unambiguous set of executions."""
    if not filled or filled <= 0:
        return None
    seen = {}
    for fill in executions:
        key, shares = fill.get('id'), fill.get('shares')
        price = price_text(fill.get('price'))
        if (not key or not price or not isinstance(shares, int) or shares <= 0
                or symbol is not None and symbol != fill.get('symbol')
                or side is not None and side != fill.get('side')):
            return None
        if seen.setdefault(key, (shares, price)) != (shares, price):
            return None
    if sum(qty for qty, _ in seen.values()) != filled:
        return None
    return price_text(sum(qty * Decimal(price) for qty, price in seen.values()) / filled)


def make_view(session, reports, order_rows, *, now=None):
    from .sdk_session import BoundaryError, number, records
    now = now or datetime.now(TZ)
    day = now.strftime('%Y%m%d')
    selected = session.accounts[session.account_key]
    fills, executions = {}, {}
    seen = set()
    for fill in reports['fills']:
        if fill.get('day') != day:
            continue
        executions.setdefault(fill['broker_id'], []).append(fill)
        identity = (fill['broker_id'], fill['id'])
        if identity not in seen:
            fills[fill['broker_id']] = fills.get(fill['broker_id'], 0) + fill['shares']
            seen.add(identity)
    rows, issues, unknown_qty = {}, {}, {}
    unconfirmed_ids = {t['broker_id'] for t in reports['trades'] if t.get('day', '') != day}

    def identity_conflict(row, symbol, side):
        if row['symbol'] != symbol or row['side'] != side:
            if not row['symbol'] or not symbol:
                raise ValueError('在途原單身分不符，無法確認受影響標的')
            reason = '相同在途單號對應不同商品或方向'
            issues[row['symbol']] = issues[symbol] = reason
            row['issue'] = reason
        return bool(row.get('issue'))

    terminal = ('Filled', 'Cancelled', 'PartFilled_Cancelled', 'Failed')
    for t in reports['trades']:
        if not t['broker_id'] or t['lot'] != 'Common':
            continue
        trade_day = t.get('day', '')
        if trade_day and trade_day != day:
            continue
        side = 'B' if t['side'] == 'Buy' else 'S'
        prior = rows.get(t['broker_id'])
        if prior and identity_conflict(prior, t['symbol'], side):
            continue
        filled = max(t['filled'], fills.get(t['broker_id'], 0))
        qty = t.get('quantity', 0)
        rows[t['broker_id']] = dict(broker_id=t['broker_id'], symbol=t['symbol'],
            side=side, quantity=qty, filled=filled,
            remaining=max(0, qty-filled), price=t.get('price', ''), price_type=t.get('price_type', 'LMT'),
            tif=t.get('tif', ''), condition=t.get('condition', ''), day=trade_day,
            terminal=t['status'] in terminal or (qty > 0 and filled >= qty),
            status=t['status'], name=t['name'], price_confirmed=t.get('price_confirmed', False),
            source='SDK 交易快取', revision='')
        if not trade_day:
            rows[t['broker_id']]['issue'] = '委託交易日尚未確認，不能當作今日委託'
            issues[t['symbol']] = rows[t['broker_id']]['issue']
    # Accepted order reports can cover mobile orders absent from get_trades().
    observed = sorted(records(order_rows), key=lambda r: str(r.get('ReportTimeN') or r.get('ReportTime') or r.get('CNTN') or ''))
    for r in observed:
        if str(r.get('TradeDate', '')) != day or str(r.get('OrdLot', '')) != '0':
            continue
        if r.get('Account') is not None and str(r['Account']) != selected['account']:
            raise ValueError('在途委託回報帳號不符')
        if r.get('BrokerId') is not None and str(r['BrokerId']) != selected['broker']:
            raise ValueError('在途委託回報分公司不符')
        if str(r.get('ErrCode', '')).strip() not in ('', '0', '0000', '000000'):
            continue
        key = str(r.get('OrderNo', ''))
        kind = str(r.get('OrderFunc', ''))
        if not key or kind not in ('I', 'M', 'C', 'D'):
            continue
        row = rows.get(key)
        if (row and not row['day'] and row['symbol'] == str(r.get('StockID', ''))
                and row['side'] == str(r.get('Side', ''))):
            # Never carry yesterday's filled quantity/status into a dated row.
            row = None
        if row is None:
            qty = 0 if kind == 'C' else number(r.get('Qty', 0)) * 1000
            row = dict(broker_id=key, symbol=str(r.get('StockID', '')), side=str(r.get('Side', '')),
                quantity=qty, filled=fills.get(key, 0), remaining=0, price='', price_type='LMT',
                tif='', condition=str(r.get('OrdClass', '')), day=day, terminal=False,
                status='Submitted', name='', price_confirmed=False, source='券商委託回報', revision='')
        if identity_conflict(row, str(r.get('StockID', row['symbol'])), str(r.get('Side', row['side']))):
            continue
        if kind == 'C':
            # Only a strictly later, comparable report can resolve an unknown amendment.
            stamp = str(r.get('ReportTimeN') or r.get('ReportTime') or '').strip()
            try:
                qty = number(r.get('AfterQty')) * 1000
            except (BoundaryError, ArithmeticError):
                qty = -1
            if qty < 0 or qty < row['filled']:
                unknown_qty[key] = stamp if unknown_qty.get(key) != '' else ''
            else:
                prior_stamp = unknown_qty.get(key)
                if (prior_stamp and stamp.isdigit() and prior_stamp.isdigit()
                        and len(stamp) == len(prior_stamp) and stamp > prior_stamp):
                    del unknown_qty[key]
                row['quantity'] = qty
                row['amendment_at'] = stamp
        if kind in ('I', 'M') and not (kind == 'I' and row['price_confirmed']):
            row['price'] = price_text(r.get('Price', row['price']))
            row['price_type'] = 'MKT' if str(r.get('PriceFlagN', '2')) == '1' else 'LMT'
            row['price_confirmed'] = kind == 'M' or row['price_confirmed']
        row['filled'] = max(row['filled'], fills.get(key, 0))
        row['remaining'] = max(0, row['quantity'] - row['filled'])
        row['tif'] = {'R': 'ROD', 'T': 'IOC', 'F': 'FOK'}.get(str(r.get('TimeInForceN', '')), r.get('TimeInForceN') or row['tif'])
        if kind == 'D':
            row.update(terminal=True, status='Cancelled', remaining=0)
        elif row['quantity'] and row['filled'] >= row['quantity']:
            row.update(terminal=True, status='Filled', remaining=0)
        row['source'] = '券商委託／成交回報與 SDK 快取'
        if key in unconfirmed_ids:
            row['issue'] = '同一單號的資料屬於不同交易日或日期未確認，等待當日原單核對'
            issues[row['symbol']] = row['issue']
        rows[key] = row
    for row in rows.values():
        if row['broker_id'] in unknown_qty:
            row['quantity_unconfirmed'] = True
            row['issue'] = '改量後的股數待券商確認'
        if row['symbol'] in issues:
            row['issue'] = issues[row['symbol']]
        row['price'] = price_text(row['price'])
        body = {k: v for k, v in row.items() if k not in ('revision', 'source')}
        row['revision'] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24]
        # Price detail is display-only. It never participates in a control revision.
        if not row.get('issue') and row['filled'] and row['filled'] <= row['quantity']:
            row['average_fill'] = execution_average(executions.get(row['broker_id'], ()), row['filled'],
                                                    symbol=row['symbol'], side=row['side'])
        row['can_reprice'] = False
        row['can_cancel'] = not row.get('issue') and not row['terminal'] and row['remaining'] > 0
    return dict(account_key=session.account_key, account_label=session.account_label,
                environment=session.environment, generation=session.generation, day=day,
                read_at=now.isoformat(), orders=list(rows.values()), symbol_issues=issues)


# Only orders bound to a current ledger command can be called ours. An external
# execution can create a position and a synthetic ENTRY in the ledger as well.
AUTO_EXITS = frozenset(('TP', 'STOP_ROD', 'MARKET_ROD', 'EXTREME', 'TIMED_ROD', 'IOC'))
OPEN_CONTROLS = frozenset(('pending', 'submitted', 'unknown'))


def _uncertain_bindings(state, venue):
    """Keep incomplete current evidence out of the external-order controls."""
    ids, pending, names = set(), set(), set()
    day = (state.get('day') or '').replace('-', '')
    iso_day = f'{day[:4]}-{day[4:6]}-{day[6:]}'
    for key in state['orders'].keys() | venue.keys():
        order = state['orders'].get(key)
        original = venue.get(key)
        if order is None and historical_order(original, iso_day):
            continue
        if (order is None or order.get('external')) and (original is None or original.get('external')):
            continue  # A materialized external entry is never a Bubble submission.
        cmd = (original or {}).get('command', {})
        name = cmd.get('sdk_name')
        if name:
            names.add(name)
        left, right = (order or {}).get('broker_id'), (original or {}).get('broker_id')
        unit = state.get('units', {}).get((order or {}).get('unit'))
        if (not order or not original or not unit or left != right
                or bool(order.get('external')) != bool(original.get('external'))):
            ids.update(x for x in (left, right) if x)
        if (not left and not right and not (order or {}).get('terminal')
                and not (original or {}).get('terminal')
                and (original or {}).get('send_state') not in ('queued', 'not_sent')):
            symbol = cmd.get('symbol') or (unit or {}).get('symbol')
            side = cmd.get('side')
            if not side and unit:
                side = unit['side']
                if order['purpose'] != 'ENTRY':
                    side = 'SHORT' if side == 'LONG' else 'LONG'
            if symbol and side in ('LONG', 'SHORT'):
                pending.add((symbol, 'B' if side == 'LONG' else 'S'))
    return ids, pending, names


def working_rows(state, venue, run_id, view=None):
    """Freeze the evidence shown at confirmation. Never infer ownership by symbol."""
    day = (state['day'] or '').replace('-', '')
    paper = view is None
    rows, owned = [], {}
    incomplete, pending_ids, strategy_names = (set(), set(), set()) if paper else _uncertain_bindings(state, venue)
    for key, order in state['orders'].items():
        if paper and order['terminal']:
            continue
        original = venue.get(key)
        if order.get('external') or not original or original.get('external'):
            continue
        native = key if paper else original.get('broker_id')
        if not native or native in incomplete:
            continue
        owned.setdefault(native, []).append((key, order, original))
        if paper:
            cmd = original['command']
            rows.append(dict(broker_id=key, day=day, symbol=cmd['symbol'],
                             side='B' if cmd['side'] == 'LONG' else 'S',
                             quantity=order['qty'], filled=order['filled'],
                             remaining=order['qty'] - order['filled'], terminal=False,
                             price=cmd['price'], price_type=cmd.get('price_type', 'LMT'),
                             tif=cmd.get('tif', 'ROD'), can_cancel=bool(order['broker_id']),
                             status='PARTIAL' if order['filled'] else 'WORKING'))
    if not paper:
        rows = [dict(row) for row in view['orders']]
    pending = {c['broker_id'] for c in state.get('order_controls', {}).values()
               if c.get('day') == day and c.get('action') == 'cancel' and c['status'] in OPEN_CONTROLS}
    for row in rows:
        native = row['broker_id']
        matches = owned.get(native, [])
        name = str(row.get('name') or '').strip()
        uncertain = (row.get('issue') or row.get('day') != day or len(matches) > 1 or native in incomplete
                     or not row['symbol'] or row['side'] not in ('B', 'S')
                     or not matches and (name in strategy_names or not name and (row['symbol'], row['side']) in pending_ids)
                     or not paper and (view['day'] != day or row['symbol'] in view['symbol_issues']))
        row.update(origin='other', logical_order=None, can_stop=False)
        if len(matches) == 1:
            key, order, original = matches[0]
            cmd = original['command']
            purpose = order['purpose']
            unit = state['units'][order['unit']]
            uncertain = (uncertain or original.get('broker_id') != order['broker_id']
                         or row['symbol'] != cmd['symbol'] or cmd['symbol'] != unit['symbol']
                         or cmd['unit'] != unit['ticket'] or cmd['purpose'] != purpose
                         or row['side'] != ('B' if cmd['side'] == 'LONG' else 'S')
                         or purpose != 'ENTRY' and purpose not in AUTO_EXITS
                         or not paper and name and name != cmd.get('sdk_name'))
            if not uncertain:
                position = unit['opened'] - unit['closed']
                row.update(origin='bubble_entry' if purpose == 'ENTRY' else 'bubble_exit',
                           logical_order=key, purpose=purpose, ticket=unit['ticket'],
                           position=position, position_side=unit['side'], entry_cond=unit.get('entry_cond'),
                           can_stop=position > 0 and unit['intent'] != 'MANUAL'
                           and unit['exit'] in (None, key))
                if (order['terminal'] or original.get('terminal') or order['want_cancel']
                        or order['cancel_pending'] or original.get('cancel_sent')
                        or row['filled'] != order['filled'] or row['quantity'] != order['qty']):
                    row['can_cancel'] = False
                    if not row['terminal']:
                        row['issue'] = '等待撤單確認' if order['cancel_pending'] else '原單及成交數量待核對'
        if uncertain:
            row.update(origin='unverified', issue=row.get('issue') or '委託來源待核對')
        if native in pending and not row['terminal']:
            row['issue'] = '等待撤單確認'
        row['can_cancel'] = bool(row['can_cancel'] and not row['terminal'] and row['remaining'] > 0
                                 and not row.get('issue') and native not in pending)
        scope = [run_id, day, native, row.get('revision'), row['origin'], row['logical_order'],
                 row['symbol'], row['side'], row['remaining'], row.get('ticket'),
                 row.get('position'), row['can_stop']]
        row['cancel_token'] = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32]
    return rows


def cancellation_plan(payload, run_id, rows):
    """Resolve a single order or the exact, explicitly confirmed list of automatic exits."""
    if payload.get('action') != 'cancel' or 'price' in payload:
        raise ValueError('在途委託只提供撤單，不能改價')
    if payload.get('run_id') != run_id or payload.get('confirmed') is not True:
        raise ValueError('請先核對目前帳本並確認撤單明細')
    items, scope = payload.get('orders'), payload.get('scope')
    if (not isinstance(items, list) or not items or scope not in ('single', 'auto')
            or scope == 'single' and len(items) != 1):
        raise ValueError('請確認本次撤單範圍')
    by_id = {row['broker_id']: row for row in rows}
    plan = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('撤單明細格式錯誤')
        row = by_id.pop(item.get('broker_id'), None)
        if not row or not row['can_cancel'] or row['cancel_token'] != item.get('cancel_token'):
            raise ValueError('委託或部位已變更、重複或待確認，請更新明細後再操作')
        if scope == 'auto' and row['origin'] != 'bubble_exit':
            raise ValueError('一鍵全撤只適用泡泡自動出場單')
        stop = item.get('stop_monitoring', False)
        if type(stop) is not bool or (stop and not row['can_stop']):
            raise ValueError('這筆委託不能停止該部位的自動出場監控')
        if 'price' in item or item.get('action', 'cancel') != 'cancel':
            raise ValueError('在途委託只提供撤單，不能改價')
        request = {key: row[key] for key in ('broker_id', 'symbol', 'day', 'origin', 'logical_order',
                                            'remaining', 'filled', 'side')}
        request.update(action='cancel', scope=scope, manual_intervention=bool(row['logical_order']),
                       stop_monitoring=stop, ticket=row.get('ticket'))
        plan.append((row, request))
    return plan
