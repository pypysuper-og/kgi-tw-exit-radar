"""Process workbench position events and return proposed actions.

Each event owns a private snapshot. Brokerage effects belong to the caller,
which commits the snapshot and proposed actions together before dispatch.
"""
from copy import deepcopy
from datetime import time, timedelta
from decimal import Decimal

from .order_options import accept_exit_phase, contract_for_day, observed_exit_phase
from .position_accounting import (
    active_order, allocate_close, allocate_entry, average, entries, find_cycle,
    is_credit, new_cycle, position_key,
)
from .prices import (
    DEFAULT_GUARD_TICKS, align, clamp, decimal, guard_ticks, limit_guard, move,
    targets, timed_best_price, product_for,
)
from .trading_time import stamp
from .short_sales import effective_rule, minimum_price
from .order_control import finish_manual_cancel
from .working_orders import OPEN_CONTROLS

MARKET_OPEN = time(9)
CLOSING_START = time(13, 25)
MARKET_CLOSE = time(13, 30)
DEFAULT_EXIT_REPRICE_SECONDS = 30

DEFAULTS = {
    'fee': '.000285', 'tax': '.0015', 'borrow': '0',
    'take_profit': '.032', 'stop_loss': '.028', 'daily_limit': '10000000',
    'buffer_ticks': 2, 'sweep_ticks': 3, 'limit_guard_ticks': DEFAULT_GUARD_TICKS,
    'cool': '13:15:00', 'force': '13:20:00', 'auction': '13:25:00',
    'closing_fallback': '13:25:00', 'sleep': '07:50:00',
    'boot': '08:15:00', 'deadline': '08:40:00',
    'heartbeat_start': '08:45:00', 'heartbeat_end': '13:35:00',
    'heartbeat_seconds': 3, 'stale_seconds': 6, 'order_timeout_seconds': 10,
    'exit_reprice_seconds': DEFAULT_EXIT_REPRICE_SECONDS,
}

CLOSE_GOALS = frozenset(('STOP', 'FORCE', 'EXTREME', 'CLOSING'))
PRIORITY_EXITS = CLOSE_GOALS - {'STOP'}
AT_LIMIT_EXITS = frozenset(('MARKET_ROD', 'EXTREME'))
TERMINAL_REPORTS = frozenset(('CANCELLED', 'FILLED', 'REJECTED'))
CANCEL_NOTES = {
    'NO_FILL_REPRICE': '出場單逾時未有新成交，撤銷確認後重新計價',
    'TIMED_REPRICE': '限定時間出場的一檔價已變，撤單核對後重新掛單',
    'CLOSING_HANDOFF': '13:25 交接，撤單核對後補掛最後一盤',
}


def initial(config=None):
    settings = DEFAULTS.copy()
    settings.update(config or {})
    guard_ticks(settings)
    exit_reprice_seconds(settings)
    for field in ('take_profit', 'stop_loss', 'fee', 'tax', 'borrow', 'daily_limit'):
        if Decimal(settings[field]) < 0:
            raise ValueError(field)
    if not (Decimal(settings['stop_loss']) < 1 and
            Decimal(settings['fee']) + Decimal(settings['tax']) < 1):
        raise ValueError('費率／停損設定不合法')

    for field in ('buffer_ticks', 'sweep_ticks', 'heartbeat_seconds', 'stale_seconds', 'order_timeout_seconds'):
        value = settings[field]
        if not isinstance(value, int) or value < 1:
            raise ValueError(field)
    cutoff = time.fromisoformat(settings['cool'])
    force = time.fromisoformat(settings['force'])
    fallback = time.fromisoformat(settings['closing_fallback'])
    auction = time.fromisoformat(settings['auction'])
    if not MARKET_OPEN <= cutoff <= force <= fallback < MARKET_CLOSE or fallback < auction:
        raise ValueError('出清時間須在停止進場後，最後一盤補掛須在收盤集合競價期間')

    return {
        'config': settings, 'day': None, 'ready': False, 'frozen': True,
        'units': {}, 'orders': {}, 'contracts': {}, 'disposal': [],
        'used': '0', 'seq': 0, 'seen_fills': [], 'quotes': {},
        'last_health': None, 'retry': 0, 'retry_at': None,
        'phase': None, 'boot_warned': False, 'now': None,
    }


def exit_reprice_seconds(config):
    interval = config.get('exit_reprice_seconds', DEFAULT_EXIT_REPRICE_SECONDS)
    if type(interval) is not int or not 0 < interval < 2**53:
        raise ValueError('出場重掛等待秒數須為可精確表示的正整數')
    return interval


def _parse_schedule_time(value):
    try:
        clock = time.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError('請輸入有效的台北市場時間') from None
    wall_time = clock.isoformat()
    if clock.tzinfo is not None or clock.microsecond or value not in (wall_time[:5], wall_time):
        raise ValueError('時間格式須為 HH:MM 或 HH:MM:SS')
    return clock


def normalize_schedule(config, values):
    supplied = DEFAULTS | config | values
    if 'force' not in values:
        supplied['force'] = min(time.fromisoformat(supplied['force']), CLOSING_START).isoformat()
    cutoff, force, fallback = map(_parse_schedule_time, (
        supplied['cool'], supplied['force'], supplied['closing_fallback'],
    ))
    if force > CLOSING_START:
        raise ValueError('尾盤出場時間不得晚於 13:25:00')
    if not CLOSING_START <= fallback < MARKET_CLOSE:
        raise ValueError('最後一盤補掛須在收盤集合競價期間')
    schedule = {
        'force': force.isoformat(), 'cool': min(cutoff, force).isoformat(),
        'closing_fallback': CLOSING_START.isoformat(),
    }
    initial(config | schedule)
    return schedule, cutoff.isoformat() if cutoff > force else None


def action_blocked(state, symbol):
    return state['frozen'] or symbol in state.get('symbol_holds', ())


def short_sale_restriction(state, unit, now):
    if unit.get('exit_cond') != 'SHORT_DayTrade':
        return None
    symbol = unit['symbol']
    contract = state.get('contracts', {}).get(symbol, {})
    rejection = state.get('short_sale_limits', {}).get(symbol)
    if rejection and stamp(rejection['since']).date() != now.date():
        rejection = None
    rule = effective_rule(contract, symbol, now.date(), rejection and rejection['reference'])
    if rule:
        rule['since'] = (rejection['since'] if rejection else
                         now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    return rule


def short_sale_wait(state, unit, now):
    restriction = short_sale_restriction(state, unit, now)
    if restriction is None:
        return False
    if minimum_price(restriction, now.date(), unit['symbol']) > Decimal(unit['high']):
        return True
    if CLOSING_START <= now.time() < MARKET_CLOSE and not restriction['strict']:
        return False
    quote = state['quotes'].get(unit['symbol'])
    if not quote or quote['trade_shares'] <= 0:
        return True
    reference = restriction['reference']
    at = stamp(quote['at'])
    valid = (stamp(restriction['since']) < at <= now and at.date() == now.date()
             and Decimal(quote['last']) >= Decimal(reference))
    return not valid


def entry_cutoff(config):
    return min(CLOSING_START, time.fromisoformat(config['cool']), time.fromisoformat(config['force']))


def revoke_unsubmitted_stop(unit):
    """Re-arm price monitoring only when there is no outstanding stop effect."""
    if unit.get('intent') in ('STOP', 'EXTREME') and unit.get('exit_trigger'):
        unit.pop('exit_trigger')
        unit.pop('stop_basis', None)
        unit['intent'] = 'TP'
        unit['state'] = 'TP_PENDING' if unit.get('exit') else 'EXIT_WATCH'


def newer_exit_trade(unit, timestamp, total):
    """Across reconnects a tied timestamp needs evidence of a later print."""
    boundary = unit.get('trigger_after')
    if not boundary:
        return True
    previous = stamp(boundary)
    if timestamp != previous:
        return timestamp > previous
    prior = unit.get('trigger_after_volume')
    return type(prior) is int and type(total) is int and 0 < prior < total


def invalidate_exit_quotes(state):
    """A new feed cannot give an old conditional decision a second life."""
    quotes = state.get('quotes', {})
    state.update(quotes={}, exit_market={})
    for unit in state['units'].values():
        order = state['orders'].get(unit.get('exit'))
        # A restored subscription may replay the previous connection's last print.
        for source in (quotes.get(unit.get('symbol')), unit.get('exit_trigger'),
                       unit.get('take_profit_trigger')):
            if source:
                at = source.get('trade_at') or source.get('at')
                total = source.get('total_volume')
                if at and newer_exit_trade(unit, stamp(at), total):
                    unit['trigger_after'] = at
                    # Never carry a count forward to a different source time.
                    unit.pop('trigger_after_volume', None)
                    if type(total) is int and total > 0:
                        unit['trigger_after_volume'] = total
        unit.pop('stop_basis', None)
        unit.pop('take_profit_trigger', None)
        if unit.get('intent') in ('STOP', 'EXTREME') and unit.get('exit_trigger'):
            for key in [*entries(unit), unit.get('exit')]:
                leg = state['orders'].get(key)
                if (not leg or not (leg.get('cancel_pending') or leg.get('want_cancel'))
                        or scheduled_cancel_reason(leg, unit) != 'STOP_TRIGGER'):
                    continue
                if leg.get('cancel_pending'):
                    # Only the dispatch queue can establish whether this can retire.
                    leg['cancel_reason'] = 'REVOKED_STOP'
                else:
                    leg['want_cancel'] = False
                    leg.pop('cancel_reason', None)
            if not order or order.get('purpose') in ('TP', 'ENTRY'):
                revoke_unsubmitted_stop(unit)
        if (order and not order.get('broker_id') and not order.get('filled')
                and not order.get('terminal') and order.get('exit_stage') != 'CLOSING'):
            # An unacknowledged stop can still be in flight. Wait for the dispatcher.
            order['quote_revoked'] = True


def scheduled_cancel_reason(order, unit):
    # A queued cancellation from an older journal may have no reason.
    # Keep independent protective cancellations outside the cutoff rule.
    if order.get('cancel_reason'):
        return order['cancel_reason']
    if (unit['intent'] in ('STOP', 'EXTREME') and unit.get('exit_trigger')
            and not unit.get('external_closed') and order['purpose'] in ('TP', 'ENTRY')
            and (order['purpose'] == 'ENTRY' or 'qty' not in order or _open_qty(order) <= _remainder(unit))):
        return 'STOP_TRIGGER'
    if unit.get('external_closed') or unit['intent'] not in ('TP', 'FORCE', 'CLOSING'):
        return None
    if order['purpose'] == 'ENTRY':
        return 'ENTRY_CUTOFF'
    if (unit['intent'] == 'FORCE' and order['purpose'] in ('TP', 'STOP_ROD')
            and _open_qty(order) == _remainder(unit)):
        return 'FORCE'
    return None


def closing_intent(clock, config):
    if clock >= CLOSING_START:
        return 'CLOSING'
    return 'FORCE' if clock >= time.fromisoformat(config['force']) else None


def _remainder(unit):
    return unit['opened'] - unit['closed']


def _open_qty(order):
    return order['qty'] - order['filled']


def _positive_lots(shares):
    return isinstance(shares, int) and not isinstance(shares, bool) and shares > 0 and shares % 1000 == 0


def reduce(state, event):
    """Compute a state transition without performing external operations."""
    transition = _EventTransition(state, event)
    transition.run()
    return transition.book, transition.commands


class _EventTransition:
    def __init__(self, state, event):
        arrival = stamp(event['at'])
        if state['now'] and arrival < stamp(state['now']):
            raise ValueError('at 是本機收件時間，必須單調；原始成交時間另存 source_at')
        self.book = deepcopy(state)
        self.event = event
        self.now = arrival
        self.at = arrival.isoformat()
        self.day = arrival.date()
        self.date_key = self.day.isoformat()
        self.clock = arrival.time()
        self.book['now'] = self.at
        self.config = self.book['config']
        self.orders = self.book['orders']
        self.units = self.book['units']
        self.commands = []
        self.live_prices = bool(event.get('live_quotes'))
        self.scoped = bool(event.get('broker_scope'))
        self.simulation = bool(event.get('simulate_exits'))

    def run(self):
        kind = self.event['type']
        if kind == 'SIMULATION_SETTINGS' and self.simulation:
            self._simulation_settings()
            return
        if kind == 'EXIT_REPRICE_SETTING':
            self.config['exit_reprice_seconds'] = exit_reprice_seconds({
                'exit_reprice_seconds': self.event['seconds'],
            })
            return
        if kind == 'RESUME_EXTERNAL_TP':
            self._resume_exit_watch()
            return
        if kind == 'SCHEDULE':
            schedule, _ = normalize_schedule(self.config, self.event['schedule'])
            self.config.update(schedule)
            if not self.event['evaluate']:
                return
            kind = 'TIMER'
            self.event = self.event | {'trading_day': True}

        self.is_timer = kind == 'TIMER'
        self.session_exit = closing_intent(self.clock, self.config)
        self.entry_cutoff = entry_cutoff(self.config)
        handler = self._HANDLERS.get(kind)
        if handler is None:
            raise ValueError('未知事件 ' + kind)
        handler(self)

    @property
    def _open_session(self):
        return MARKET_OPEN <= self.clock < MARKET_CLOSE

    def _simulation_settings(self):
        self.config.update(initial(self.config | self.event['config'])['config'])
        for unit in self.units.values():
            if _remainder(unit) > 0 and not unit.get('simulated_exit'):
                take_profit, stop_loss = self._targets(unit)
                unit.update(tp=str(take_profit), sl=str(stop_loss))
                unit.pop('take_profit_trigger', None)

    def _resume_exit_watch(self):
        unit = self.units[self.event['ticket']]
        if self.book['day'] == self.date_key and unit['intent'] == 'MANUAL' and not unit['exit']:
            unit.pop('take_profit_trigger', None)
            if unit.get('exit_trigger'):
                unit.update(intent='STOP', state='WAIT_EXIT_QUOTE')
            else:
                unit.update(intent='TP', state='EXIT_WATCH')

    def _targets(self, unit):
        return targets(average(unit), unit['side'], self.config, Decimal(unit['low']),
                       Decimal(unit['high']), self.day, symbol=unit.get('symbol'))

    def _propose(self, kind, **fields):
        number = self.book['seq'] + 1
        self.book['seq'] = number
        command_id = f'cmd-{number}'
        self.commands.append({'id': command_id, 'kind': kind, 'at': self.at, **fields})
        return command_id

    def _alert(self, message, **details):
        self._propose('ALERT', message=message, **details)

    def _hold(self, message, symbol=None):
        if self.scoped and symbol:
            holds = self.book.setdefault('symbol_holds', {})
            if holds.get(symbol) == message:
                return
            holds[symbol] = message
        else:
            self.book['frozen'] = True
        self._alert(message)

    def _blocked(self, unit):
        return action_blocked(self.book, unit['symbol'])

    def _has_entry(self, unit):
        return any(active_order(self.orders[order_id]) for order_id in entries(unit))

    def _request_cancel(self, order_id, reason=None, **evidence):
        if self.simulation or order_id is None:
            return
        order = self.orders[order_id]
        if order['cancel_pending'] or not active_order(order):
            return
        native_id = order['broker_id']
        if not native_id:
            if reason and not order['want_cancel']:
                order['cancel_reason'] = reason
            order['want_cancel'] = True
            return
        order.update(cancel_pending=True, since=self.at)
        details = {}
        if reason:
            order['cancel_reason'] = reason
            if reason in CANCEL_NOTES:
                details['message'] = CANCEL_NOTES[reason]
        self._propose('CANCEL', order=order_id, order_id=native_id, unit=order['unit'], **details, **evidence)

    def _cancel_entries(self, unit, reason=None):
        for order_id in entries(unit):
            self._request_cancel(order_id, reason)

    def _create_order(self, unit, purpose, shares, price, *, stage=None, basis=None):
        if shares <= 0 or self._blocked(unit):
            return
        entry = purpose == 'ENTRY'
        if not entry and unit['exit']:
            raise ValueError('同一 TradeUnit 不得同時保留兩張有效出場單')
        symbol = unit['symbol']
        extras = {}
        if not entry:
            restriction = short_sale_restriction(self.book, unit, self.now)
            if restriction:
                reference = restriction['reference']
                if purpose != 'TIMED_ROD':
                    price = max(Decimal(price), minimum_price(restriction, self.day, symbol))
                extras.update(short_sale_reference=reference,
                              short_sale_strict=restriction['strict'],
                              short_sale_trade_at=self.book['quotes'].get(symbol, {}).get('at'),
                              quote_max_age=self.config['stale_seconds'])
        if purpose == 'STOP_ROD':
            extras['quote_at'] = basis['at']
            if basis.get('depth_at'):
                extras['quote_depth_at'] = basis['depth_at']
        if purpose == 'TIMED_ROD':
            extras['quote_max_age'] = self.config['stale_seconds']
        if stage:
            extras['exit_stage'] = stage
        if purpose == 'MARKET_ROD':
            extras['price_type'] = 'MKT'
        if purpose in ('STOP_ROD', 'MARKET_ROD', 'EXTREME') and unit.get('exit_trigger'):
            extras['exit_trigger'] = unit['exit_trigger']

        side = unit['side'] if entry else ('LONG' if unit['side'] == 'SHORT' else 'SHORT')
        condition = unit['entry_cond'] if entry else unit['exit_cond']
        order_id = self._propose(
            'CREATE', unit=unit['ticket'], trade_unit=unit['entry_id'], purpose=purpose,
            symbol=symbol, side=side, shares=shares, price=str(price), tif='ROD',
            order_cond=condition, mode='COMMON', **extras,
        )
        order = {
            'unit': unit['ticket'], 'broker_id': None, 'qty': shares, 'filled': 0,
            'purpose': purpose, 'terminal': None, 'terminal_filled': None,
            'cancel_pending': False, 'want_cancel': False, 'since': self.at,
        }
        if purpose == 'TIMED_ROD':
            order['timed_price'] = str(price)
        if stage:
            order['exit_stage'] = stage
        if purpose == 'TP':
            trigger = unit['take_profit_trigger']
            order['take_profit_trigger'] = trigger
            self.commands[-1]['take_profit_trigger'] = trigger
        self.orders[order_id] = order
        if entry:
            unit.setdefault('entries', []).append(order_id)
            if not unit['entry']:
                unit['entry'] = order_id
        else:
            unit['exit'] = order_id

    def _market_phase(self, symbol):
        if not self._open_session:
            return 'UNKNOWN'
        if self.clock >= min(CLOSING_START, time.fromisoformat(self.config['auction'])):
            return 'LIMIT_ROD'
        if not self.live_prices:
            return 'CONTINUOUS'
        observation = self.book.get('exit_market', {}).get(symbol)
        if observation is None:
            return 'UNKNOWN'
        return observed_exit_phase(observation['phase'], stamp(observation['at']), self.now)

    def _best_exit_price(self, unit):
        depth = self.event.get('timed_depth', {}) if self.live_prices else self.book['quotes']
        close_side = 'LONG' if unit['side'] == 'SHORT' else 'SHORT'
        restriction = short_sale_restriction(self.book, unit, self.now)
        minimum = (minimum_price(restriction, self.day, unit['symbol'])
                   if restriction else None)
        return timed_best_price(depth.get(unit['symbol']), close_side, self.now,
                                self.config['stale_seconds'], unit['low'], unit['high'],
                                symbol=unit['symbol'], minimum_sell=minimum)

    def _operator_controls(self, order_id):
        return any(c.get('logical_order') == order_id and c['status'] in OPEN_CONTROLS
                   for c in self.book.get('order_controls', {}).values())

    def _retain_timed_order(self, order_id, order, price):
        order['timed_reprice_at'] = self.at
        self._propose('EXIT_REPRICE', message='限定時間出場同價續掛，倒數重計',
                      order=order_id, order_id=order['broker_id'], price=str(price),
                      remaining=_open_qty(order))

    def _review_timed_order(self, unit, order_id, order):
        if not self.is_timer or order['cancel_pending'] or order['want_cancel'] or not order['broker_id']:
            return
        original = (self.event.get('working_exit_prices', {}).get(order_id)
                    if self.scoped else order['timed_price'])
        if original is None or self._operator_controls(order_id):
            return
        progress = [order.get('ack_at') or order['since'], order.get('last_fill_at'),
                    order.get('timed_reprice_at')]
        elapsed = (self.now - max(stamp(mark) for mark in progress if mark)).total_seconds()
        if elapsed < exit_reprice_seconds(self.config):
            return
        quote = self._best_exit_price(unit)
        if quote is None:
            unit['state'] = 'TIMED_ROD_WAIT_DEPTH'
            return

        if quote == Decimal(original):
            self._retain_timed_order(order_id, order, quote)
        else:
            order['reprice_progress_at'] = max((mark for mark in progress if mark), key=stamp)
            self._request_cancel(order_id, 'TIMED_REPRICE', previous_price=str(original),
                                 next_price=str(quote), remaining=_open_qty(order))


    def _exit_step(self, unit):
        if self._blocked(unit) or unit.get('simulated_exit'):
            return
        shares = _remainder(unit)
        if self.simulation:
            unit['state'] = ('CLOSED' if shares <= 0 else
                             'CLOSE_REMAINDER' if self.clock >= MARKET_CLOSE else 'EXIT_WATCH')
            if shares > 0:
                self._settle_simulation(unit, shares)
            return

        phase = self._market_phase(unit['symbol'])
        if unit['intent'] == 'FORCE' and self.clock >= CLOSING_START:
            unit['intent'] = 'CLOSING'

        outstanding = self._working_exits(unit['ticket'], self.orders)
        if len(outstanding) > 1:
            for order_id in outstanding:
                self._request_cancel(order_id)
            return

        order_id = next(iter(outstanding), None)
        unit['exit'] = order_id
        restriction = short_sale_restriction(self.book, unit, self.now)
        daily = self.book['contracts'].get(unit['symbol'], {}).get('short_sale')
        unavailable = (unit['exit_cond'] == 'SHORT_DayTrade' and daily and
                       (daily['status'] in ('BANNED', 'UNKNOWN') or daily['day'] != self.day.strftime('%Y%m%d')))
        if (unit['intent'] != 'MANUAL' and shares > 0 and self.clock < MARKET_CLOSE
                and (unavailable or restriction and short_sale_wait(self.book, unit, self.now))):
            if unit['intent'] == 'TP' and not order_id:
                tp, sl = self._targets(unit)
                unit.update(tp=str(unit.get('manual_take_profit', tp)), sl=str(sl))
            unit.pop('stop_basis', None)
            if restriction and (not unit.get('short_wait_at') or unit.get('short_resumed_at')):
                unit['short_wait_at'] = self.at
                unit.pop('short_resumed_at', None)
            unit['state'] = 'SHORT_SALE_WAIT'
            if order_id and _open_qty(self.orders[order_id]) > shares:
                self._request_cancel(order_id)
            return
        # Record a genuine resumption separately from the closing auction exception.
        if (restriction and unit.get('short_wait_at') and not unit.get('short_resumed_at')
                and unit['intent'] != 'MANUAL' and shares > 0 and self.clock < CLOSING_START):
            at = self.book['quotes'][unit['symbol']]['at']
            if self._fresh(stamp(at)):
                unit['short_resumed_at'] = self.at
        if order_id:
            self._maintain_exit(unit, order_id, phase, shares)
        else:
            self._start_exit(unit, phase, shares, restriction)

    @staticmethod
    def _working_exits(ticket, orders):
        return [key for key, row in orders.items()
                if row['unit'] == ticket and row['purpose'] != 'ENTRY' and active_order(row)]

    def _maintain_exit(self, unit, order_id, phase, shares):
        order = self.orders[order_id]
        purpose, goal = order['purpose'], unit['intent']
        if purpose == 'IOC' or order['terminal']:
            # A terminal report does not release shares until its fill watermark is complete.
            return
        if goal == 'CLOSING' and purpose not in AT_LIMIT_EXITS:
            if self.clock < MARKET_CLOSE:
                self._request_cancel(order_id, 'CLOSING_HANDOFF')
                unit['state'] = 'CLOSING_RECONCILE'
            return
        balance = _open_qty(order)
        if purpose == 'TIMED_ROD' and goal == 'FORCE':
            if balance != shares:
                self._request_cancel(order_id)
            elif not order['cancel_pending']:
                unit['state'] = 'TIMED_ROD_PENDING'
                self._review_timed_order(unit, order_id, order)
            return
        if goal != 'MANUAL' and purpose in AT_LIMIT_EXITS:
            if balance > shares:
                self._request_cancel(order_id)
            return
        if phase == 'UNKNOWN' and goal in ('STOP', 'EXTREME'):
            unit['state'] = 'WAIT_MARKET_EXIT'
            return
        if purpose == 'STOP_ROD' and goal == 'STOP':
            if balance != shares:
                self._request_cancel(order_id)
            return

        untriggered_legacy_tp = (self._open_session and purpose == 'TP'
                                 and not order.get('take_profit_trigger'))
        if goal != 'TP' or unit['dirty'] or untriggered_legacy_tp:
            timed = goal == 'FORCE' and balance == shares
            if timed and self._best_exit_price(unit) is None:
                unit['state'] = 'TIMED_ROD_WAIT_DEPTH'
                return
            self._request_cancel(order_id, 'FORCE' if timed else None)

    def _start_exit(self, unit, phase, shares, restriction):
        goal = unit['intent']
        if shares == 0:
            unit['state'] = 'WAIT_ENTRY' if not unit['opened'] and self._has_entry(unit) else 'CLOSED'
            return
        if self.clock >= MARKET_CLOSE:
            unit['state'] = 'CLOSE_REMAINDER'
            return
        if goal == 'MANUAL':
            unit['state'] = 'MANUAL_REVIEW'
            return
        if goal == 'TP':
            self._watch_take_profit(unit, shares)
            return
        if goal == 'FORCE':
            quote = self._best_exit_price(unit)
            if quote is None:
                unit['state'] = 'TIMED_ROD_WAIT_DEPTH'
            else:
                self._create_order(unit, 'TIMED_ROD', shares, quote, stage='FORCE')
                unit.update(dirty=False, state='TIMED_ROD_PENDING')
            return

        is_long = unit['side'] == 'LONG'
        lower, upper = Decimal(unit['low']), Decimal(unit['high'])
        extreme = lower if is_long else upper
        if goal == 'CLOSING':
            self._create_order(unit, 'EXTREME', shares, extreme, stage='CLOSING')
            unit.update(dirty=False, state='CLOSING_ROD_PENDING')
            return
        if phase == 'UNKNOWN':
            unit['state'] = 'WAIT_MARKET_EXIT'
            return

        if phase == 'CONTINUOUS' and goal == 'STOP':
            route = unit.get('exit_route')
            guard_trigger = unit.get('exit_trigger', {}).get('reason') == 'LIMIT_GUARD'
            if not restriction and route != 'LIMIT_ROD' and (route == 'MARKET_ROD' or guard_trigger):
                self._create_order(unit, 'MARKET_ROD', shares, '0')
                unit.update(dirty=False, state='MARKET_ROD_PENDING')
                return
            if not route:
                self._start_stop_limit(unit, shares, lower, upper, extreme)
                return

        self._create_order(unit, 'EXTREME', shares, extreme)
        unit.update(dirty=False, state='EXTREME_PENDING')

    def _watch_take_profit(self, unit, shares):
        tp, sl = self._targets(unit)
        selected = unit.get('manual_take_profit', str(tp))
        unit.update(tp=str(selected), sl=str(sl), dirty=False)
        trigger = unit.get('take_profit_trigger')
        if trigger and Decimal(trigger['target']) == Decimal(selected) and not self.session_exit:
            self._create_order(unit, 'TP', shares, selected)
            unit['state'] = 'TP_PENDING'
        else:
            unit.pop('take_profit_trigger', None)
            unit['state'] = 'EXIT_WATCH'

    def _sweep_basis(self, unit, quote):
        # Only use the contra side that actually priced the decision.
        field = 'ask' if unit['side'] == 'SHORT' else 'bid'
        depth_at = quote.get('depth_at')
        if (Decimal(quote[field]) > 0 and quote[field + '_shares'] > 0
                and (not depth_at or self._fresh(stamp(depth_at)))):
            return dict(at=quote['at'], base=quote[field], depth_at=depth_at)
        return dict(at=quote['at'], base=quote['last'])

    def _start_stop_limit(self, unit, shares, lower, upper, extreme):
        basis = unit.pop('stop_basis', None)
        if not basis:
            quote = self.book['quotes'].get(unit['symbol'])
            if (not quote or stamp(quote['at']).date() != self.day or stamp(quote['at']) > self.now
                    or not self.live_prices and not self._fresh(stamp(quote['at']))):
                if self.live_prices:
                    unit['state'] = 'WAIT_EXIT_QUOTE'
                else:
                    self._hold('掃單缺少新鮮行情，等待重新對帳／行情')
                return
            basis = self._sweep_basis(unit, quote)
        is_short = unit['side'] == 'SHORT'
        base = Decimal(basis['base'])
        if base <= 0:
            base = extreme
        base = clamp(align(base, is_short, self.day, symbol=unit['symbol']), lower, upper)
        steps = self.config['sweep_ticks'] * (1 if is_short else -1)
        try:
            price = move(base, steps, self.day, symbol=unit['symbol'])
        except ValueError:
            price = extreme
        self._create_order(unit, 'STOP_ROD', shares, clamp(price, lower, upper), basis=basis)
        unit.update(dirty=False, state='STOP_ROD_PENDING')

    def _fresh(self, timestamp):
        return 0 <= (self.now - timestamp).total_seconds() <= self.config['stale_seconds']

    def _request_exit(self, unit, goal):
        current = unit['intent']
        if current == 'MANUAL' or unit.get('simulated_exit'):
            return
        if current not in PRIORITY_EXITS or goal == 'CLOSING' or (goal, current) == ('FORCE', 'EXTREME'):
            unit['intent'] = goal
        if not self._blocked(unit):
            self._cancel_entries(unit, 'ENTRY_CUTOFF' if goal in ('FORCE', 'CLOSING') else None)
            self._exit_step(unit)

    def _settle_simulation(self, unit, shares):
        if self.book['day'] != self.date_key or not self._open_session:
            return
        goal = unit['intent']
        trigger, scheduled = {}, None
        if goal == 'STOP':
            trigger = unit.get('exit_trigger', {})
            locked = trigger.get('reason') == 'LIMIT_GUARD'
            reason, label = ('LIMIT_GUARD', '停板保護') if locked else ('STOP', '停損')
        elif goal in ('FORCE', 'CLOSING'):
            reason, (label, scheduled) = 'TIME', (
                ('限時出場', self.config['force']) if goal == 'FORCE'
                else ('尾盤出場', CLOSING_START.isoformat())
            )
        elif goal == 'TP' and not self.session_exit and unit.get('take_profit_trigger'):
            trigger = unit['take_profit_trigger']
            reason, label = 'TP', '停利'
        else:
            return

        record = {
            'id': unit['ticket'], 'at': self.at, 'symbol': unit['symbol'], 'side': unit['side'],
            'entry_cond': unit['entry_cond'], 'entry_order_class': unit.get('entry_order_class'),
            'origin': unit.get('origin'), 'shares': shares, 'average': str(average(unit)),
            'reason': reason, 'label': label, 'reference_price': trigger.get('price'),
            'source_at': trigger.get('trade_at'), 'trigger': deepcopy(trigger),
            'sources': self._remaining_fills(unit), 'scheduled_at': scheduled,
        }
        self.book.setdefault('simulation_exits', []).append(record)
        unit['simulated_exit'] = True
        self._propose('SIMULATED_EXIT', record=record,
                      message=f"{unit['symbol']} · {shares:,} 股 · {label}，已模擬出場。未送券商委託。")

    def _remaining_fills(self, unit):
        """Attribute a simulated exit only to the still-open portions of fills."""
        unassigned_closed = unit['closed']
        sources = []
        for fill in unit.get('entry_fills', ()):
            size = fill['shares']
            if unassigned_closed >= size:
                unassigned_closed -= size
                continue
            sources.append({
                **fill, 'shares': size - unassigned_closed,
                'broker_id': self.orders[fill['order']]['broker_id'],
            })
            unassigned_closed = 0
        return sources

    @staticmethod
    def _is_ordinary_stop(unit, order):
        return (order['purpose'] in ('STOP_ROD', 'IOC') and unit['intent'] == 'STOP'
                and unit.get('exit_trigger', {}).get('reason') != 'LIMIT_GUARD')

    def _review_idle_order(self, unit):
        if unit.get('state') == 'SHORT_SALE_WAIT' or short_sale_wait(self.book, unit, self.now):
            return
        order_id = unit['exit']
        order = self.orders.get(order_id)
        if not order or not order['broker_id'] or order['terminal'] or order['cancel_pending'] or order['want_cancel']:
            return
        take_profit = (order['purpose'] == unit['intent'] == 'TP' and bool(order.get('take_profit_trigger')))
        if not take_profit and not self._is_ordinary_stop(unit, order):
            return
        if self.scoped and order_id not in self.event.get('working_exits', ()):
            return
        if self._operator_controls(order_id):
            return
        progress = order.get('last_fill_at')
        if progress is None and order['filled']:
            # Old books may lack a last-fill time. Start the inactivity clock at this observation.
            progress = self.at
            order['last_fill_at'] = progress
        progress = progress or order.get('ack_at') or order['since']
        elapsed = (self.now - stamp(progress)).total_seconds()
        if elapsed < exit_reprice_seconds(self.config):
            return
        if take_profit:
            unit.pop('take_profit_trigger', None)
            unit['take_profit_after'] = self.at
        order['reprice_progress_at'] = progress
        self._request_cancel(order_id, 'NO_FILL_REPRICE')

    def _remember_short_sale(self, symbol, reference, *, renew=False):
        restrictions = self.book.setdefault('short_sale_limits', {})
        previous = restrictions.get(symbol)
        if previous and stamp(previous['since']).date() == self.day and Decimal(previous['reference']) >= Decimal(reference):
            if renew:
                previous['since'] = self.at
        else:
            restrictions[symbol] = {'reference': reference, 'since': self.at}

    def _finish_order(self, order_id):
        order = self.orders[order_id]
        if active_order(order):
            return
        unit = self.units[order['unit']]
        order.update(cancel_pending=False, want_cancel=False)
        finish_manual_cancel(self.book, order, self.at)
        if order['purpose'] == 'ENTRY':
            if order['terminal'] == 'REJECTED':
                self._alert('開倉被拒絕；保留已占用日額度以採保守計算', unit=unit['ticket'])
        else:
            self._finish_exit(unit, order_id, order)
        self._exit_step(unit)

    def _finish_exit(self, unit, order_id, order):
        if unit['exit'] == order_id:
            unit['exit'] = None
        automatic = unit['intent'] != 'MANUAL'
        if automatic and order.get('short_sale_rejection'):
            self._remember_short_sale(unit['symbol'], order['short_sale_rejection'], renew=True)
            return
        if automatic and order.get('exit_restriction'):
            unit['exit_route'] = order['exit_restriction']
            return
        if order['terminal'] == 'REJECTED':
            if self.scoped:
                unit['intent'] = 'MANUAL'
            detail = order.get('rejection_message') or '券商拒絕新單'
            unit['exit_rejection'] = detail
            self._hold('出場委託被拒絕，禁止自動重送：' + detail, unit['symbol'])
            return

        if not automatic or order['purpose'] != 'IOC' or _remainder(unit) <= 0 or unit['intent'] == 'CLOSING':
            return
        intentional_withdrawal = (order.get('local_withdraw')
                                  or order.get('cancel_reason') == 'NO_FILL_REPRICE'
                                  or order.get('explicit_cancel') and self._is_ordinary_stop(unit, order))
        if not intentional_withdrawal:
            unit['intent'] = 'EXTREME'


    def _load_reference(self):
        packet = self.event
        date_key = packet['day']
        if date_key != self.date_key:
            raise ValueError('非當日參考資料')
        opening = packet['type'] == 'BOOTSTRAP'
        if date_key != self.book['day']:
            if not opening:
                raise ValueError('商品資料日期與帳本不符')
            if not self.simulation:
                unfinished = any(_remainder(unit) or self._has_entry(unit) or unit['exit']
                                 for unit in self.units.values())
                if unfinished:
                    self._hold('跨日仍有未解決委託／部位，禁止清空')
                    return
            self.units.clear()
            self.orders.clear()
            self.book.update(day=date_key, seen_fills=[], quotes={}, used='0', short_sale_limits={},
                             exit_market={}, symbol_holds={}, boot_warned=False)
            if self.simulation:
                self.book['external_imports'] = {}

        for symbol, item in packet['contracts'].items():
            floor = decimal(item['low'])
            ceiling = decimal(item['high'])
            if not (floor < ceiling and align(floor, True, self.day, symbol=symbol) == floor
                    and align(ceiling, True, self.day, symbol=symbol) == ceiling):
                raise ValueError('漲跌停參考價非法')
        self.book.update(contracts=packet['contracts'], disposal=packet['disposal'])
        if opening:
            self.book.update(phase='RECONCILE', frozen=True, ready=True, exit_market={})
            if self.live_prices:
                invalidate_exit_quotes(self.book)
            self._propose('RECONCILE_REQUIRED')

    def _enter(self):
        request = self.event
        symbol = request['symbol']
        if not self.book['ready'] or self.book['day'] != self.date_key or action_blocked(self.book, symbol):
            raise ValueError('尚未完成當日初始化與三方對帳')
        if not MARKET_OPEN <= self.clock < self.entry_cutoff:
            raise ValueError('不在允許開倉時段')
        product = self.book['contracts'].get(symbol)
        instrument = product_for(symbol)
        if not product or not instrument or product.get('product') != instrument or not product.get('daytrade'):
            raise ValueError('未驗證的股票或 ETF 整張當沖資格')
        if symbol in self.book['disposal']:
            raise ValueError('處置股禁止開倉')

        direction = request['side']
        if direction not in ('LONG', 'SHORT'):
            raise ValueError('方向')
        shares = request['shares']
        price = decimal(request['price'])
        if not _positive_lots(shares):
            raise ValueError('只接受正整股股數')
        lower = Decimal(product['low'])
        upper = Decimal(product['high'])
        if not lower <= price <= upper or align(price, True, self.day, symbol=symbol) != price:
            raise ValueError('開倉價格非法')
        if (request['entry_cond'] not in product['entry_conditions'][direction]
                or request['exit_cond'] not in product['exit_conditions'][direction]):
            raise ValueError('未核准的開倉／平倉交易別')
        _, protective = targets(price, direction, self.config, lower, upper, self.day, symbol=symbol)
        is_short = direction == 'SHORT'
        buffer = self.config['buffer_ticks']
        if (is_short and protective > move(upper, -buffer, self.day, symbol=symbol)
                or not is_short and protective < move(lower, buffer, self.day, symbol=symbol)):
            raise ValueError('停損空間不足')

        reserve = shares * (upper if is_short else price)
        next_used = Decimal(self.book['used']) + reserve
        if next_used > Decimal(self.config['daily_limit']):
            raise ValueError('每日累計開倉額度不足')
        ticket = request['ticket']
        if ticket in self.units:
            raise ValueError('ticket 重複')
        cycle = find_cycle(self.book, symbol, direction, credit=is_credit(request))
        if cycle is None:
            cycle = {
                'ticket': ticket, 'entry_id': None, 'symbol': symbol, 'side': direction,
                'low': str(lower), 'high': str(upper), 'entry_cond': request['entry_cond'],
                'exit_cond': request['exit_cond'], 'opened': 0, 'closed': 0,
                'notional': '0', 'cost_basis': '0', 'closed_basis': '0',
                'entry_fills': [], 'entry': None, 'entries': [], 'exit': None,
                'intent': 'TP', 'state': 'ENTRY_PENDING', 'dirty': False,
                'tp': None, 'sl': None, 'reserved': '0', 'source_orders': [],
            }
            self.units[ticket] = cycle
        cycle['reserved'] = str(Decimal(cycle['reserved']) + reserve)
        self.book['used'] = str(next_used)
        self.book.setdefault('open_requests', {})[ticket] = cycle['ticket']
        self._create_order(cycle, 'ENTRY', shares, price)

    def _accept_ack(self):
        order_id = self.event['order']
        order = self.orders[order_id]
        broker_id = self.event['order_id']
        if not isinstance(broker_id, str) or not broker_id:
            raise ValueError('缺少券商委託單號')
        if any(row is not order and row['broker_id'] == broker_id for row in self.orders.values()):
            raise ValueError('券商單號重複；必須先按帳號／日期分區')
        if order['broker_id'] and broker_id != order['broker_id']:
            raise ValueError('同一命令對應不同券商單號')
        order['broker_id'] = broker_id
        order.setdefault('ack_at', self.at)
        unit = self.units[order['unit']]
        if order['purpose'] == 'ENTRY' and not unit['entry_id']:
            unit['entry_id'] = broker_id
        if order['want_cancel'] and not self._blocked(unit):
            self._request_cancel(order_id, order.get('cancel_reason'))
        self._exit_step(unit)

    def _accept_fill(self):
        fill = self.event
        order_id = fill['order']
        order = self.orders[order_id]
        unit = self.units[order['unit']]
        if not order['broker_id']:
            self._hold('成交尚未配對券商單號；先緩存回報並核實 ACK', unit['symbol'])
            return
        fill_key = f"{order_id}:{fill['execution_id']}"
        if fill_key in self.book['seen_fills']:
            return
        shares = fill['shares']
        price = decimal(fill['price'])
        if not _positive_lots(shares):
            raise ValueError('成交數量單位未正規化')

        total = order['filled'] + shares
        entry_fill = order['purpose'] == 'ENTRY'
        issue = None
        if order['qty'] < total:
            issue = '成交超過原委託股數'
        elif order['terminal'] and order['terminal_filled'] < total:
            issue = '終態累計成交與晚到成交衝突，重新對帳'
        elif not entry_fill and shares > _remainder(unit):
            issue = '偵測超額沖銷'
        if issue:
            self._hold(issue, unit['symbol'])
            return

        self.book['seen_fills'].append(fill_key)
        order.update(filled=total, last_fill_at=self.at)
        if entry_fill:
            unit = self._allocate_entry_fill(unit, order, order_id, shares, price)
        else:
            allocate_close(unit, shares)
        if not order['terminal'] and total == order['qty']:
            order.update(terminal='FILLED', terminal_filled=total)
        self._finish_order(order_id)
        if not _remainder(unit) and not self._has_entry(unit) and not self._working_exits(unit['ticket'], self.orders):
            self._resolve_close_alert(unit)
        self._exit_step(unit)

    def _allocate_entry_fill(self, original, order, order_id, shares, price):
        fill_id = self.event['execution_id']
        shares = self._offset_opposite(original, order_id, fill_id, shares, price)
        if not shares:
            return original
        cycle = find_cycle(self.book, original['symbol'], original['side'], credit=is_credit(original))
        if cycle is None:
            already_closed = original['opened'] > 0 and _remainder(original) == 0
            cycle = new_cycle(self.book, original, f'{order_id}:{fill_id}') if already_closed else original
        allocate_entry(cycle, order_id, fill_id, shares, price, origin='workbench', at=self.event['at'])
        if not cycle['entry_id']:
            cycle['entry_id'] = order['broker_id']
        take_profit, stop_loss = self._targets(cycle)
        cycle.update(tp=str(take_profit), sl=str(stop_loss))
        if self.session_exit and cycle['intent'] != 'MANUAL':
            cycle['intent'] = self.session_exit
        return cycle

    def _offset_opposite(self, origin, order_id, fill_id, shares, price):
        symbol = origin['symbol']
        for unit in self.units.values():
            opposite = origin['side'] != unit['side'] and is_credit(origin) == is_credit(unit)
            if not opposite or unit['symbol'] != symbol:
                continue
            allocated = min(shares, _remainder(unit))
            if allocated <= 0:
                continue
            allocate_close(unit, allocated)
            unit['external_closed'] = unit.get('external_closed', 0) + allocated
            proceeds = Decimal(unit.get('external_exit_value', '0')) + price * allocated
            unit['external_exit_value'] = str(proceeds)
            unit.setdefault('closing_fills', []).append({
                'order': order_id, 'id': fill_id, 'shares': allocated, 'price': str(price),
            })
            unit.update(dirty=True, state='EXTERNAL_RECONCILE')
            self._cancel_entries(unit)
            self._request_cancel(unit['exit'])
            if self.scoped:
                self.book.setdefault('symbol_holds', {})[symbol] = '反向成交待核對'
            else:
                self.book.update(frozen=True, phase='RECONCILE')
            self._propose('RECONCILE_REQUIRED')
            shares -= allocated
        return shares

    def _accept_terminal(self):
        packet = self.event
        order_id = packet['order']
        order = self.orders[order_id]
        status, total = packet['status'], packet['cumulative_filled']
        if status not in TERMINAL_REPORTS:
            raise ValueError('不是可接受的終態')
        if not isinstance(total, int) or not order['filled'] <= total <= order['qty']:
            raise ValueError('缺少可信終態累計成交股數')
        if status == 'FILLED' and total != order['qty']:
            raise ValueError('FILLED 必須全數成交')
        unit = self.units[order['unit']]
        if order['terminal']:
            if total != order['terminal_filled']:
                self._hold('重複終態數量衝突', unit['symbol'])
            return

        purpose = order['purpose']
        restriction = packet.get('exit_restriction')
        short_reference = packet.get('short_sale_reference')
        if status == 'REJECTED' and purpose != 'ENTRY' and short_reference and unit.get('exit_cond') == 'SHORT_DayTrade':
            order['short_sale_rejection'] = short_reference
        if ((purpose == 'IOC' and status == 'REJECTED' and restriction in ('MARKET_ROD', 'LIMIT_ROD'))
                or (purpose == 'MARKET_ROD' and status != 'FILLED' and restriction == 'LIMIT_ROD')):
            order['exit_restriction'] = restriction

        if status == 'CANCELLED':
            if (purpose not in ('IOC', 'ENTRY') and not order['cancel_pending']
                    and not order.get('exit_restriction')):
                self._observe_external_cancel(unit, purpose)
            if packet.get('explicit_cancel'):
                order['explicit_cancel'] = True
        if status == 'REJECTED' and packet.get('rejection_message'):
            order['rejection_message'] = packet['rejection_message']
        order.update(terminal=status, terminal_filled=total)
        self._finish_order(order_id)

    def _observe_external_cancel(self, unit, purpose):
        if self.scoped and unit['intent'] != 'MANUAL':
            if purpose == 'TP':
                unit.pop('take_profit_trigger', None)
                unit['take_profit_after'] = self.at
                self._propose('EXIT_REPRICE', message='外部撤銷停利單，成交對齊後重新監控觸價', unit=unit['ticket'])
                return
            if purpose == 'STOP_ROD':
                self._propose('EXIT_REPRICE', message='外部撤銷停損單，成交對齊後重新掃價', unit=unit['ticket'])
                return
        unit['intent'] = 'MANUAL'
        self._cancel_entries(unit)
        self._alert('外部刪單：停止自動接管；剩餘部位需人工確認', unit=unit['ticket'])

    def _retain_after_cancel_check(self):
        order_id = self.event['order']
        order = self.orders[order_id]
        if not order['cancel_pending'] or order['terminal']:
            return
        timed = self.event['type'] == 'TIMED_CANCEL_RETAINED'
        reasons = ('TIMED_REPRICE', 'CLOSING_HANDOFF', 'ENTRY_CUTOFF', 'FORCE', 'STOP_TRIGGER', 'REVOKED_STOP') if timed else ('NO_FILL_REPRICE',)
        reason = order.get('cancel_reason') or scheduled_cancel_reason(order, self.units[order['unit']])
        if reason not in reasons:
            return
        order.update(cancel_pending=False, want_cancel=False)
        order.pop('cancel_reason', None)
        order.pop('reprice_progress_at', None)
        if timed and self.event['same_price'] is not None:
            self._retain_timed_order(order_id, order, self.event['same_price'])

    def _operation_failed(self):
        self._hold('委託操作失敗或結果不明：' + self.event['message'], self.event.get('symbol'))

    def _handoff_manual(self):
        unit = self.units[self.event['ticket']]
        unit['intent'] = 'MANUAL'
        self._cancel_entries(unit)
        self._request_cancel(unit['exit'])
        unit['state'] = 'MANUAL_REVIEW'
        self._alert('外部改單／平倉歸屬待核實，禁止自動結案', unit=unit['ticket'])

    def _set_short_sale_limit(self):
        if self.book['day'] == self.date_key:
            self._remember_short_sale(self.event['symbol'], self.event['reference'],
                                      renew=self.event.get('renew', False))

    def _observe_market(self, symbol, at, phase):
        market = self.book.setdefault('exit_market', {})
        previous = market.get(symbol)
        if previous and not accept_exit_phase(stamp(previous['at']), previous['phase'], at, phase):
            return False
        market[symbol] = {'at': at.isoformat(), 'phase': phase}
        return True

    def _on_market_phase(self):
        symbol = self.event['symbol']
        if self._observe_market(symbol, stamp(self.event['source_at']), self.event['market_phase']):
            for unit in self.units.values():
                if unit['symbol'] == symbol and unit['intent'] in CLOSE_GOALS:
                    self._request_exit(unit, unit['intent'])


    def _on_quote(self):
        incoming = self.event
        if incoming.get('mode') != 'COMMON' or incoming.get('indicative', False):
            return
        timestamp = stamp(incoming['source_at'])
        if not self._fresh(timestamp):
            return
        symbol = incoming['symbol']
        previous = self.book['quotes'].get(symbol)
        if previous and timestamp <= stamp(previous['at']):
            return
        for field in ('last', 'bid', 'ask'):
            value = Decimal(incoming[field])
            if not value.is_finite() or value < 0:
                raise ValueError('非法行情')

        fields = ('last', 'bid', 'ask', 'trade_shares', 'bid_shares', 'ask_shares')
        quote = {name: incoming[name] for name in fields}
        total = incoming.get('total_volume')
        if type(total) is int and total > 0:
            quote['total_volume'] = total
        if incoming.get('depth_at'):
            quote['depth_at'] = incoming['depth_at']
        reported_market_order = incoming.get('market_order_allowed', not self.live_prices)
        allowed = reported_market_order is True and quote['trade_shares'] > 0 and Decimal(quote['last']) > 0
        quote.update(at=timestamp.isoformat(), recorded_at=incoming.get('recorded_at', incoming['at']),
                     market_order_allowed=allowed)
        self.book['quotes'][symbol] = quote
        if self.live_prices and not incoming.get('retained_trade') and quote['trade_shares'] > 0:
            self._observe_market(symbol, timestamp, 'CONTINUOUS' if allowed else 'LIMIT_ROD')
        if self.book['day'] != self.date_key or not self._open_session:
            return

        product = self.book['contracts'].get(symbol)
        eligible = (product and product_for(symbol) and product.get('product') == product_for(symbol)
                    and (not self.live_prices or contract_for_day(product, self.day, exit_only=True)))
        for unit in self.units.values():
            if unit['symbol'] != symbol or _remainder(unit) <= 0 or unit.get('simulated_exit'):
                continue
            if self.simulation and self._blocked(unit):
                continue
            if unit['intent'] in CLOSE_GOALS:
                self._request_exit(unit, unit['intent'])
            if unit['intent'] == 'TP':
                self._evaluate_thresholds(unit, quote, timestamp, product if eligible else None)

    def _evaluate_thresholds(self, unit, quote, timestamp, product):
        total = quote.get('total_volume')
        if not newer_exit_trade(unit, timestamp, total):
            return
        fills = unit.get('entry_fills')
        if fills and (self.live_prices or self.event.get('retained_trade')):
            opened_at = stamp(fills[-1]['at'])
            if (self.live_prices and timestamp <= opened_at
                    or self.event.get('retained_trade') and stamp(quote['recorded_at']) < opened_at):
                return
        if (unit.get('state') == 'SHORT_SALE_WAIT' or
                unit['sl'] is None and short_sale_restriction(self.book, unit, self.now)):
            self._exit_step(unit)
        last = Decimal(quote['last'])
        if last <= 0 or quote['trade_shares'] <= 0 or unit['sl'] is None:
            return

        sequence = {'total_volume': total} if total is not None else {}
        is_long = unit['side'] == 'LONG'
        stop = Decimal(unit['sl'])
        ticks = guard_ticks(self.config)
        guard = None
        if product and (not self.live_prices or type(self.event.get('market_order_allowed')) is bool):
            lower = Decimal(product['low'])
            upper = Decimal(product['high'])
            if lower <= last <= upper:
                guard = limit_guard(lower, upper, is_long, ticks, self.day, symbol=unit['symbol'])
        guard_crossed = guard is not None and (last <= guard if is_long else last >= guard)
        if guard_crossed:
            unit['exit_trigger'] = {
                'reason': 'LIMIT_GUARD', 'trade_at': quote['at'], 'price': str(last),
                'guard': str(guard), 'ticks': ticks, **sequence,
            }
            self._request_exit(unit, 'STOP')
            return
        stop_crossed = last <= stop if is_long else last >= stop
        if stop_crossed:
            if self.live_prices and not self.simulation:
                # Preserve the trigger's basis while an earlier order settles.
                unit['stop_basis'] = self._sweep_basis(unit, quote)
            unit['exit_trigger'] = {
                'reason': 'NET_STOP', 'trade_at': quote['at'], 'price': str(last), 'guard': unit['sl'], **sequence,
            }
            self._request_exit(unit, 'STOP')
            return

        if self.session_exit or unit['tp'] is None or unit.get('take_profit_trigger'):
            if short_sale_restriction(self.book, unit, self.now) and unit.get('take_profit_trigger'):
                self._exit_step(unit)
            return
        reset_at = unit.get('take_profit_after')
        if reset_at and timestamp <= stamp(reset_at):
            return
        target = Decimal(unit.get('manual_take_profit', unit['tp']))
        crossed = last >= target if is_long else last <= target
        if crossed and Decimal(unit['low']) <= last <= Decimal(unit['high']):
            unit['take_profit_trigger'] = {
                'trade_at': quote['at'], 'price': str(last), 'target': str(target), **sequence,
            }
            self._exit_step(unit)

    def _reconnect(self, delay, *, attempt=0):
        self.book.update(phase='RECONNECT', ready=False, frozen=True, retry=attempt,
                         retry_at=(self.now + timedelta(seconds=delay)).isoformat())

    def _on_disconnect(self):
        self._reconnect(1)
        if self.live_prices:
            invalidate_exit_quotes(self.book)
        self._alert('斷線凍結：未知結果委託不得重送')

    def _on_health(self):
        self.book['last_health'] = self.at
        message = self.event
        if not (message['api_ok'] and message['report_channel_ok'] and message['quote_channel_ok']):
            if self.live_prices:
                invalidate_exit_quotes(self.book)
            self._reconnect(1)
            self._alert('連線／通道檢測失敗')

    def _on_boot_failed(self):
        if self.book['phase'] != 'BOOTING':
            raise ValueError('沒有進行中的初始化')
        attempt = self.book['retry']
        self._reconnect((1, 2, 5)[min(attempt, 2)], attempt=attempt + 1)
        self._alert('初始化失敗，等待退避重試：' + self.event['message'])

    def _reconcile(self):
        snapshot = self.event
        if (not self.book['ready'] or self.book['day'] != self.date_key
                or snapshot['day'] != self.book['day'] or not snapshot['consistent']):
            self._hold('三方對帳未通過')
            return

        holds = snapshot.get('symbol_holds', {}) if self.scoped else {}
        positions = {ticket for ticket, unit in self.units.items() if unit['symbol'] not in holds}
        expected_orders = {order_id for order_id, order in self.orders.items() if order['unit'] in positions}
        confirmed_orders, confirmed_units = snapshot['orders'], snapshot['units']
        if expected_orders != set(confirmed_orders) or positions != set(confirmed_units):
            self._hold('對帳有缺漏或未歸屬委託；需匯入／人工配對')
            return

        self._check_order_snapshot(confirmed_orders, snapshot.get('local_queued', ()))
        for ticket, observed in confirmed_units.items():
            self._apply_unit_snapshot(ticket, observed, confirmed_orders)

        inventory = {}
        for ticket in positions:
            unit = self.units[ticket]
            key = position_key(unit['symbol'], credit=is_credit(unit))
            change = _remainder(unit) if unit['side'] == 'LONG' else -_remainder(unit)
            inventory[key] = inventory.get(key, 0) + change
        if inventory != snapshot['strategy_inventory']:
            self._hold('成交帳與實際策略庫存差額不一致')
            return

        self.orders.update(deepcopy(confirmed_orders))
        for key in confirmed_orders:
            order = self.orders[key]
            if order.get('manual_cancel_id') and not active_order(order):
                finish_manual_cancel(self.book, order, self.at)
        self.book.update(
            seen_fills=list(dict.fromkeys(self.book['seen_fills'] + snapshot['seen_fills'])),
            symbol_holds=holds, frozen=False, phase='READY', retry=0, retry_at=None,
        )
        if snapshot.get('review_only'):
            # A replacement journal must pass the same checks, including at the
            # closing auction, without evaluating any orders before approval.
            self.book.update(frozen=True, phase='REVIEWED')
            return
        for unit in self.units.values():
            if self._blocked(unit):
                continue
            self._refresh_limits(unit)
            if self.clock >= self.entry_cutoff:
                self._cancel_entries(unit, 'ENTRY_CUTOFF')
            if self.session_exit or unit['intent'] == 'STOP':
                self._request_exit(unit, self.session_exit or 'STOP')
            else:
                self._exit_step(unit)

    def _check_order_snapshot(self, confirmed_orders, local_queued):
        for order_id, reported in confirmed_orders.items():
            persisted = self.orders[order_id]
            if any(reported[field] != persisted[field] for field in ('unit', 'qty', 'purpose')):
                raise ValueError('對帳不可更改委託歸屬／原始數量')
            total = reported['filled']
            if not 0 <= total <= reported['qty'] or (reported['terminal'] and total != reported['terminal_filled']):
                raise ValueError('對帳尚有成交缺口')
            if reported['cancel_pending'] or reported['want_cancel']:
                raise ValueError('刪單結果未釐清')
            if active_order(reported) and not reported['broker_id'] and order_id not in local_queued:
                raise ValueError('送單結果不明，不能恢復')

    def _apply_unit_snapshot(self, ticket, observed, orders):
        unit = self.units[ticket]
        acquired = sum(fill['shares'] for fill in unit.get('entry_fills', ()))
        disposed = observed.get('attributed_manual_closed', 0) + sum(
            order['filled'] for order in orders.values() if order['unit'] == ticket and order['purpose'] != 'ENTRY'
        )
        if not 0 <= disposed <= acquired or acquired != observed['opened'] or disposed != observed['closed']:
            raise ValueError('部位成交歸屬不一致')
        if acquired:
            decimal(observed['notional'])
        exits = self._working_exits(ticket, orders)
        if len(exits) > 1 or exits and _open_qty(orders[exits[0]]) > acquired - disposed:
            raise ValueError('場上出場股數超過剩餘部位')
        total_cost = Decimal(observed['notional'])
        allocated_cost = Decimal(observed['cost_basis']) + Decimal(observed['closed_basis'])
        if abs(allocated_cost - total_cost) > Decimal('0.00000001'):
            raise ValueError('持倉與已平倉成本歸屬不一致')
        unit.update({field: observed[field] for field in ('notional', 'cost_basis', 'closed_basis')})
        unit.update(opened=acquired, closed=disposed, exit=next(iter(exits), None))
        if acquired and acquired == disposed and not exits and not self._has_entry(unit):
            unit['state'] = 'CLOSED'
            self._resolve_close_alert(unit)

    def _resolve_close_alert(self, unit):
        if unit.pop('close_warned', False):
            self._alert('收盤後成交已核對，剩餘股數為零', reason='CLOSE_RESOLVED',
                        symbol=unit['symbol'], unit=unit['ticket'], shares=0)

    def _refresh_limits(self, unit):
        product = self.book['contracts'].get(unit['symbol'])
        if self.scoped and product:
            if (product['low'], product['high']) != (unit['low'], unit['high']):
                unit.update(low=product['low'], high=product['high'], dirty=True)

    def _on_timer(self):
        if not self.event['trading_day']:
            return
        boot_time = time.fromisoformat(self.config['boot'])
        sleep_time = time.fromisoformat(self.config['sleep'])
        if sleep_time <= self.clock < boot_time:
            self._sleep()
            return
        heartbeat_end = time.fromisoformat(self.config['heartbeat_end'])
        if boot_time <= self.clock < heartbeat_end and self.book['phase'] in (None, 'SLEEP'):
            self.book.update(phase='RECONNECT', frozen=True, retry_at=self.at)
        self._check_boot()
        if not self.scoped and time.fromisoformat(self.config['heartbeat_start']) <= self.clock <= heartbeat_end:
            self._check_heartbeat()

        self._check_order_timeouts()
        for unit in self.units.values():
            self._on_position_timer(unit)

    def _sleep(self):
        if self.book['phase'] == 'SLEEP':
            return
        self.book.update(phase='SLEEP', frozen=True, ready=False, quotes={}, contracts={}, disposal=[])
        self._propose('LOGOUT_REQUEST')
        if any(_remainder(unit) or self._has_entry(unit) or unit['exit'] for unit in self.units.values()):
            self._alert('日結保留未解決帳本，禁止刪除昨日部位')

    def _check_boot(self):
        retry_at = self.book['retry_at'] if self.book['phase'] == 'RECONNECT' else None
        if retry_at and self.now >= stamp(retry_at):
            self._propose(
                'BOOT_REQUEST',
                steps=['login_CA', 'select_exact_account', 'callbacks', 'subscriptions', 'daily_reference', 'reconcile'],
            )
            self.book.update(phase='BOOTING', boot_since=self.at, retry_at=None)
        if (self.clock >= time.fromisoformat(self.config['deadline']) and not self.book['boot_warned']
                and (not self.book['ready'] or self.book['frozen'])):
            self.book['boot_warned'] = True
            self._alert('08:40 初始化／對帳尚未完成')

    def _check_heartbeat(self):
        due = self.book.get('health_due')
        if not due or self.now >= stamp(due):
            self._propose('HEALTH_CHECK_REQUEST')
            if not self.book.get('health_first_requested'):
                self.book['health_first_requested'] = self.at
            next_check = self.now + timedelta(seconds=self.config['heartbeat_seconds'])
            self.book['health_due'] = next_check.isoformat()
        last = self.book['last_health'] or self.book.get('health_first_requested')
        if last and not self.book['frozen']:
            silence = (self.now - stamp(last)).total_seconds()
            if silence > self.config['stale_seconds']:
                self.book.update(frozen=True, ready=False, phase='RECONNECT', retry_at=self.at)
                self._alert('健康檢測逾時')

    def _check_order_timeouts(self):
        for order in self.orders.values():
            unresolved = not order['broker_id'] or order['cancel_pending'] or order['terminal']
            if not unresolved or not active_order(order):
                continue
            unit = self.units[order['unit']]
            if self._blocked(unit):
                continue
            age = (self.now - stamp(order['since'])).total_seconds()
            if age > self.config['order_timeout_seconds']:
                self._hold('委託／撤單／成交水位逾時，需對帳', unit['symbol'])
                if self.book['frozen']:
                    return

    def _on_position_timer(self, unit):
        if unit.get('simulated_exit'):
            return
        shares = _remainder(unit)
        if shares > 0 and self.clock >= MARKET_CLOSE and not unit.get('close_warned'):
            unit['close_warned'] = True
            order = self.orders.get(unit['exit'], {})
            self._alert('收盤後仍有未平倉', reason='CLOSE_REMAINDER', unit=unit['ticket'],
                        symbol=unit['symbol'], shares=shares, order_id=order.get('broker_id'))
        if self._blocked(unit):
            return
        if self.clock >= self.entry_cutoff:
            self._cancel_entries(unit, 'ENTRY_CUTOFF')
        if shares > 0:
            if self.session_exit:
                self._request_exit(unit, self.session_exit)
            elif self.book['day'] == self.date_key and MARKET_OPEN <= self.clock < CLOSING_START:
                self._review_idle_order(unit)

    _HANDLERS = {
        'BOOTSTRAP': _load_reference, 'REFERENCE': _load_reference, 'MANUAL_OPEN': _enter,
        'ACK': _accept_ack, 'FILL': _accept_fill, 'TERMINAL': _accept_terminal,
        'EXIT_CANCEL_RETAINED': _retain_after_cancel_check,
        'TIMED_CANCEL_RETAINED': _retain_after_cancel_check,
        'OPERATION_FAILED': _operation_failed, 'EXTERNAL_CHANGE': _handoff_manual,
        'SHORT_SALE_LIMIT': _set_short_sale_limit, 'EXIT_MARKET': _on_market_phase,
        'QUOTE': _on_quote, 'DISCONNECTED': _on_disconnect, 'HEALTH': _on_health,
        'BOOT_FAILED': _on_boot_failed, 'RECONCILE': _reconcile, 'TIMER': _on_timer,
    }
