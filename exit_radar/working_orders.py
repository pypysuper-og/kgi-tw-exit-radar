"""Selected-account order observations, separate from strategy position accounting."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json

from .trading_time import TZ


def is_credit_order(condition):
    if condition in ('0', '9', 'CASH', 'CASH_SELLING'):
        return False
    if condition in ('7', '8', 'MARGIN', 'SHORT_SELLING', 'MARGIN_DayTrade', 'SHORT_DayTrade'):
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


def make_view(session, reports, order_rows):
    from .sdk_session import number, records
    day = datetime.now(TZ).strftime('%Y%m%d')
    selected = session.accounts[session.account_key]
    fills = {}
    seen = set()
    for fill in reports['fills']:
        if fill.get('day') != day:
            continue
        identity = (fill['broker_id'], fill['id'])
        if identity not in seen:
            fills[fill['broker_id']] = fills.get(fill['broker_id'], 0) + fill['shares']
            seen.add(identity)
    rows, issues = {}, {}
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
            qty = number(r.get('Qty', 0)) * 1000
            row = dict(broker_id=key, symbol=str(r.get('StockID', '')), side=str(r.get('Side', '')),
                quantity=qty, filled=fills.get(key, 0), remaining=0, price='', price_type='LMT',
                tif='', condition=str(r.get('OrdClass', '')), day=day, terminal=False,
                status='Submitted', name='', price_confirmed=False, source='券商委託回報', revision='')
        if identity_conflict(row, str(r.get('StockID', row['symbol'])), str(r.get('Side', row['side']))):
            continue
        if kind == 'C':
            if r.get('AfterQty') is None:
                continue  # Do not invent the remaining quantity after an unparsed amendment.
            row['quantity'] = number(r['AfterQty']) * 1000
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
        if row['symbol'] in issues:
            row['issue'] = issues[row['symbol']]
        row['price'] = price_text(row['price'])
        body = {k: v for k, v in row.items() if k not in ('revision', 'source')}
        row['revision'] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24]
        row['can_reprice'] = not row.get('issue') and not row['terminal'] and row['remaining'] > 0 and row['price_type'] == 'LMT' and bool(row['price'])
        row['can_cancel'] = not row.get('issue') and not row['terminal'] and row['remaining'] > 0
    return dict(account_key=session.account_key, account_label=session.account_label,
                environment=session.environment, generation=session.generation, day=day,
                read_at=datetime.now(TZ).isoformat(), orders=list(rows.values()), symbol_issues=issues)
