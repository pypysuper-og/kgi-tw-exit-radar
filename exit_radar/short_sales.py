"""Daily exchange lists for margin short sales. No account or watchlist is sent."""
import json
import ssl
from decimal import Decimal, InvalidOperation
from urllib.request import Request, urlopen

from .prices import align, short_sale_limit

URLS = {
    'TWSE': 'https://www.twse.com.tw/exchangeReport/TWT92U?response=json',
    'TPEx': 'https://www.tpex.org.tw/openapi/v1/tpex_margin_trading_margin_mark',
}


def fetch_list(market, day):
    # Use the platform's trusted roots with mandatory certificate and host verification.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    request = Request(URLS[market], headers={'Accept': 'application/json'})
    with urlopen(request, timeout=5, context=context) as response:
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000 or response.url != request.full_url:
            raise ValueError('限空名單回應異常')
    return parse_list(market, day, json.loads(raw))


def parse_list(market, day, data):
    """Require positive, same-day evidence even for an unrestricted symbol."""
    if market == 'TWSE':
        fields = data['fields']
        if (data['stat'] != 'OK' or data['date'] != day.strftime('%Y%m%d')
                or fields[:4] != ['證券代號', '證券名稱', '暫停融券賣出', '暫停借券賣出']
                or '禁止平盤下融券' not in fields[4]):
            raise ValueError('上市限空名單日期或欄位不符')
        rows = ((r[0], r[2], r[4]) for r in data['data'])
    elif market == 'TPEx':
        roc = str(day.year - 1911) + day.strftime('%m%d')
        if not all(r['Date'] == roc for r in data):
            raise ValueError('上櫃限空名單日期不符')
        rows = ((r['SecuritiesCompanyCode'], r['BannedFromMarginShortSelling'],
                 r['SubjectToUptickRule']) for r in data)
    else:
        raise ValueError('限空名單市場不符')
    result = {}
    for symbol, banned, restricted in rows:
        symbol, banned, restricted = symbol.strip(), banned.strip(), restricted.strip()
        if not symbol or symbol in result or banned not in ('', '*') or restricted not in ('', '*'):
            raise ValueError('限空名單註記或代號異常')
        result[symbol] = 'BANNED' if banned else 'FLOOR' if restricted else 'FREE'
    if not result:
        raise ValueError('限空名單空白')
    return result


def daily_rule(lists, symbol, today, contract):
    matches = [(market, rows[symbol]) for market, (day, rows) in lists.items()
               if day == today and symbol in rows]
    market, status = matches[0] if len(matches) == 1 else ('', 'UNKNOWN')
    rule = dict(day=today, market=market, status=status)
    if status == 'FLOOR':
        try:
            price = Decimal(contract['reference'])
            if price.is_finite() and 0 < Decimal(contract['low']) <= price <= Decimal(contract['high']):
                rule['reference'] = str(price)
                return rule
        except (KeyError, InvalidOperation, TypeError, ValueError):
            pass
        rule['status'] = 'UNKNOWN'
    return rule


def minimum_price(rule, day, symbol):
    if rule.get('strict', True):
        return short_sale_limit(rule['reference'], day, symbol=symbol)
    return align(Decimal(rule['reference']), True, day, symbol=symbol)


def effective_rule(contract, symbol, day, strict_reference=None):
    """An explicit broker rejection may tighten, but never relax, the exchange floor."""
    daily = contract.get('short_sale')
    if daily and (daily.get('day') != day.strftime('%Y%m%d') or daily['status'] in ('UNKNOWN', 'BANNED')):
        return None
    if strict_reference is not None:
        strict = dict(reference=str(strict_reference), strict=True)
        if not daily or daily['status'] != 'FLOOR' or minimum_price(strict, day, symbol) >= Decimal(daily['reference']):
            return strict
    if daily and daily['status'] == 'FLOOR':
        return dict(reference=daily['reference'], strict=False)
    return None
