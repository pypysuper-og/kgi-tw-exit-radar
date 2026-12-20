"""TWSE / TPEx price grids and estimated sell tax for TWD board lots."""
import re
from datetime import date, datetime
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

# Upper bounds are exclusive when selecting the tick at a price.
BANDS = tuple((D(upper), D(tick)) for upper, tick in (
    ('10', '0.01'), ('50', '0.05'), ('100', '0.1'),
    ('500', '0.5'), ('1000', '1'), ('Infinity', '5'),
))
UNIFIED_DOLLAR_TICK = date(2027, 7, 5).isoformat()
ETF_BANDS = ((D('50'), D('.01')), (D('Infinity'), D('.05')))
# Keep leading zeroes. Foreign-currency listings and ETNs have other lot/price rules.
ETF_CODE = re.compile(r'00(?:[5-9][0-9]{1,2}|[4-9][0-9]{2}[0-9ABDLRTU])')


def is_etf(symbol):
    return bool(symbol and ETF_CODE.fullmatch(symbol))


def product_for(symbol):
    if is_etf(symbol):
        return 'ETF'
    if re.fullmatch(r'[1-9][0-9]{3}', symbol):
        return 'STOCK_COMMON'
    return None


def sell_tax(config, symbol, day):
    if not is_etf(symbol):
        return D(config['tax'])
    # Passive bond ETF exemption, keyed to the ledger date for historical playback.
    if symbol.endswith('B') and '2017-01-01' <= str(day)[:10] <= '2026-12-31':
        return D(0)
    return D('.001')


def decimal(value):
    if isinstance(value, float):
        raise TypeError('價格必須由字串或 Decimal 建立，禁止 float')
    price = D(value)
    if price.is_finite() and price > 0:
        return price
    raise ValueError('價格須為有限正數')


def preview_price(value, symbol):
    price = decimal(value)
    if is_etf(symbol) and align(price, True, symbol=symbol) != price:
        raise ValueError('ETF 價格不符合跳動檔位')
    return price


def clamp(price, low, high):
    return min(high, max(low, price))


def _bands(day, symbol):
    if is_etf(symbol):
        return ETF_BANDS
    if day is not None and str(day) >= UNIFIED_DOLLAR_TICK:
        return (*BANDS[:4], (D('Infinity'), D('1')))
    return BANDS


def _step(price, bands, *, down=False):
    return next(step for bound, step in bands if price < bound or (down and price == bound))


def align(price, up, day=None, *, symbol=None):
    price = decimal(price)
    step = _step(price, _bands(day, symbol))
    rounding = ROUND_CEILING if up else ROUND_FLOOR
    return (price / step).to_integral_value(rounding=rounding) * step


def move(price, count, day=None, *, symbol=None):
    price = decimal(price)
    if align(price, True, day, symbol=symbol) != price:
        raise ValueError('move 起點必須為合法 Tick')
    bands = _bands(day, symbol)
    for _ in range(abs(count)):
        step = _step(price, bands, down=count < 0)
        price += step if count > 0 else -step
        if price <= 0:
            raise ValueError('Tick 位移低於合法正價')
    return price


def short_sale_limit(reference, day, *, symbol=None):
    """MAT0025 requires the sell order price to be strictly above its reference."""
    reference = decimal(reference)
    at_or_above = align(reference, True, day, symbol=symbol)
    return move(at_or_above, 1, day, symbol=symbol) if at_or_above == reference else at_or_above


def targets(cost, side, cfg, low, high, day=None, *, symbol=None):
    fee, tax, borrow = D(cfg['fee']), sell_tax(cfg, symbol, day), D(cfg['borrow'])
    tp, sl = (D(cfg[key]) for key in ('take_profit', 'stop_loss'))
    if side == 'LONG':
        # Sell proceeds after tax/fee minus entry cost.
        raw_tp = cost * (1 + fee + tp) / (1 - fee - tax)
        raw_sl = cost * (1 + fee - sl) / (1 - fee - tax)
    else:
        # Entry proceeds after tax/fee/borrow minus cover cost.
        raw_tp = cost * (1 - fee - tax - borrow - tp) / (1 + fee)
        raw_sl = cost * (1 - fee - tax - borrow + sl) / (1 + fee)
    return (clamp(align(raw_tp, side == 'LONG', day, symbol=symbol), low, high),
            clamp(align(raw_sl, side == 'SHORT', day, symbol=symbol), low, high))


def current_book(book, now, max_age):
    """Use transport delay at receipt. Silence after a valid book is not a feed failure."""
    if not book:
        return False
    try:
        at = datetime.fromisoformat(book['at'])
        phase = datetime.fromisoformat(book.get('phase_at', book['at']))
        # Snapshots without an independent receipt are assessed when first read.
        received = datetime.fromisoformat(book['received_at']) if book.get('received_at') else now
        return (book.get('regular', True)
                and at.astimezone(now.tzinfo).date() == phase.astimezone(now.tzinfo).date() == now.date()
                and phase <= now and at <= now
                and 0 <= (received - at).total_seconds() <= max_age)
    except (KeyError, TypeError, ValueError):
        return False


def timed_best_price(book, side, now, max_age, low, high, *, symbol=None, minimum_sell=None):
    """Select a valid contra-side limit at the time of a new pricing decision."""
    if not current_book(book, now, max_age):
        return None
    field = 'ask' if side == 'LONG' else 'bid'
    try:
        price = decimal(book[field])
        # A minimum permitted sell price cannot improve the bid actually displayed.
        if side == 'SHORT' and minimum_sell is not None and price < minimum_sell:
            return None
        if (book[field + '_shares'] > 0 and D(low) <= price <= D(high)
                and align(price, True, now.date(), symbol=symbol) == price):
            return price
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None
    return None

DEFAULT_GUARD_TICKS = 3


def guard_ticks(config):
    ticks = config.get('limit_guard_ticks', DEFAULT_GUARD_TICKS)
    if type(ticks) is not int or not 1 <= ticks <= 100:
        raise ValueError('停板保護限 1 至 100 檔')
    return ticks


def limit_guard(low, high, long, ticks, day, *, symbol=None):
    try:
        if align(low, True, day, symbol=symbol) != low or align(high, True, day, symbol=symbol) != high:
            return None
        guard = move(low, ticks, day, symbol=symbol) if long else move(high, -ticks, day, symbol=symbol)
    except (ArithmeticError, TypeError, ValueError):
        return None
    return guard if low < guard < high else None
