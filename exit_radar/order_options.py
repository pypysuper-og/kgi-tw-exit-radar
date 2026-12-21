"""Reference application's entry-order contract; exit policy remains in the reducer."""
import re
from .prices import align, decimal
from .position_accounting import trade_conditions

WATCH_LIMIT = 50
PRICE_TYPES = ('LMT', 'MKT', 'LimitUp', 'LimitDown', 'Reference')
TIME_IN_FORCE = ('ROD', 'IOC', 'FOK')


def accept_exit_phase(previous_at, previous_phase, at, phase):
    """At a tied exchange timestamp an ambiguous replay can only narrow eligibility."""
    if at != previous_at:
        return at > previous_at
    return phase != previous_phase and (phase == 'UNKNOWN' or previous_phase == 'CONTINUOUS')


def observed_exit_phase(phase, observed, now):
    """A quiet symbol does not change the exchange's last confirmed trading mode."""
    if observed.date() != now.date() or observed > now:
        return 'UNKNOWN'
    return phase if phase in ('CONTINUOUS', 'LIMIT_ROD') else 'UNKNOWN'


# Strategy labels describe the offsetting pair. The SDK accepts the regular
# credit order conditions on create, even when history reports a DayTrade label.
CREDIT_SEND = {'MARGIN_DayTrade': 'MARGIN', 'SHORT_DayTrade': 'SHORT_SELLING'}


def send_condition(condition):
    return CREDIT_SEND.get(condition, condition)


def contract_for_day(contract, day, *, exit_only=False):
    day = str(day).replace('-', '')
    if contract and contract.get('etf_basis') == 'pending':
        return False
    return bool(contract and (re.sub(r'\D', '', contract.get('reference_date', ''))[:8] == day
                             or (exit_only and contract.get('snapshot_day') == day)))


def entry_options(body, contracts, market_price=None, *, day=None):
    symbol, side = body.get('symbol'), body.get('side')
    if symbol not in contracts or side not in ('LONG', 'SHORT'):
        raise ValueError('請選擇清單內的商品與交易方向')
    contract = contracts[symbol]
    price_type, tif = body.get('price_type', 'LMT'), body.get('tif', 'ROD')
    if price_type not in PRICE_TYPES or tif not in TIME_IN_FORCE:
        raise ValueError('不支援的價格方式或委託效期')
    daytrade_type = body.get('daytrade_type', 'cash')
    if daytrade_type not in ('cash', 'credit'):
        raise ValueError('請選擇現股或資券當沖')
    entry, exit_condition = trade_conditions(side, credit=daytrade_type == 'credit')
    if (not contract.get('daytrade') or entry not in contract['entry_conditions'][side]
            or exit_condition not in contract['exit_conditions'][side]):
        raise ValueError('這個商品未開放所選方向與交易別的當沖')
    if body.get('entry_cond') not in (None, '', entry) or body.get('exit_cond') not in (None, '', exit_condition):
        raise ValueError('進出場交易別與所選當沖類型不一致')
    lo, hi = decimal(contract['low']), decimal(contract['high'])
    if price_type == 'LMT':
        price = decimal(str(body.get('price', '')))
    elif price_type == 'MKT':
        # Maximum possible notional for either side; actual fills determine cost/targets.
        price = hi
    else:
        field = {'LimitUp': 'high', 'LimitDown': 'low', 'Reference': 'reference'}[price_type]
        price = decimal(str(contract.get(field, '0')))
    if not lo <= price <= hi or align(price, True, day, symbol=symbol) != price:
        raise ValueError('委託價格須在當日漲跌停範圍內，並符合合法跳動檔位')
    result = dict(price=str(price), price_type=price_type, tif=tif, entry_cond=entry, exit_cond=exit_condition)
    if price_type == 'MKT':
        # The stop-space check uses the latest trade, separately from maximum notional.
        risk_price = decimal(str(market_price or contract.get('reference', '0')))
        if not lo <= risk_price <= hi or align(risk_price, True, day, symbol=symbol) != risk_price:
            raise ValueError('市價委託需有合法的行情參考價')
        result['risk_price'] = str(risk_price)
    return result
