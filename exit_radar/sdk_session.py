"""Public SuperPy boundary. SDK calls stay off the ledger/event-loop thread.

Credentials exist only in this process (and the supervising parent's volatile
restart intent). Callbacks copy values immediately; no native object is queued.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, time as market_time
from decimal import Decimal
import hashlib
import importlib
from importlib import metadata
import os
import re
import threading
import time
from unicodedata import normalize
from queue import Queue, Full
from uuid import uuid4

from .trading_time import TZ
from .external_positions import classify_credit_fills, credit_report_balances
from .order_options import WATCH_LIMIT, accept_exit_phase, contract_for_day, observed_exit_phase
from .prices import align, decimal, product_for, short_sale_limit, timed_best_price
from .position_engine import CLOSING_START, MARKET_CLOSE, MARKET_OPEN, entry_cutoff
from .position_accounting import CREDIT_CONDITIONS, position_key, trade_conditions
from .working_orders import opposite_in_flight
from .order_options import send_condition
from .short_sales import daily_rule, effective_rule, minimum_price
from .windows_support import capture_failure, failure_details


class BoundaryError(ValueError):
    """Only locally authored, credential-free explanations cross the API."""


class ControlNotSent(BoundaryError):
    """A locally rejected control request made no brokerage mutation."""


class _CancelAttempt:
    """The event loop can revoke a queued cancellation until the SDK thread claims it."""
    def __init__(self, deadline):
        self.deadline = deadline
        self.started = self.closed = False


class MarketExitDeferred(ControlNotSent):
    def __init__(self, phase, at, *, not_before=None):
        super().__init__('出場委託所需市況已變更，原單尚未送出')
        self.phase = phase
        self.at = at
        self.not_before = not_before


class TimedExitDeferred(ControlNotSent):
    """The proposed timed order is no longer the current stage or price."""


class ShortSaleDeferred(ControlNotSent):
    def __init__(self, reference):
        super().__init__('限空待平盤，原委託尚未送出')
        self.reference = reference


def records(value):
    if value is None:
        raise BoundaryError('券商查詢尚未取得資料，不能視為空庫存')
    if isinstance(value, list):
        return [dict(row) for row in value]
    return value.to_dict('records')


def number(value):
    result = Decimal(str(value).replace(',', '').strip())
    if not result.is_finite() or result != result.to_integral_value():
        raise BoundaryError('券商數量格式不符，保留原委託待查')
    return int(result)


def enum_name(value):
    return getattr(value, 'name', str(value))


def _new_order_evidence(trade):
    """A failed submission must be the only operation, with no execution evidence."""
    operations = getattr(trade, 'operations', None) or ()
    attempts = [op for op in operations if enum_name(op.task) == 'NewOrder']
    op = attempts[0] if len(attempts) == 1 else None
    sequence = str(getattr(op, 'nid', '') or '').strip()
    status = getattr(trade, 'order_status', None)
    isolated = (bool(sequence) and len(operations) == 1
                and getattr(status, 'deals', None) in ([], ())
                and enum_name(getattr(status, 'status', None)) in ('None', 'Failed'))
    return op, sequence, isolated


def identity(account, broker):
    return hashlib.sha256((str(broker) + ':' + str(account)).encode()).hexdigest()[:24]


class SafeLines:
    """Complete-line redaction also covers secrets split across print writes."""
    def __init__(self, emit, secrets=(), on_marker=None):
        self.emit, self.secrets = emit, tuple(str(s) for s in secrets if s)
        self.buffer = ''
        self.flags = set()
        self.lock = threading.RLock()
        self.on_marker = on_marker

    def write(self, text):
        with self.lock:
            self.buffer += str(text)
            while '\n' in self.buffer:
                line, self.buffer = self.buffer.split('\n', 1)
                self._line(line)
            if len(self.buffer) > 8192:
                self.buffer = ''  # Never release a truncated credential fragment.
        return len(text)

    def _line(self, line):
        previous = set(self.flags)
        if re.search(r'IsSucceed\s*:\s*True', line):
            self.flags.add('login')
        if 'CA 驗證通過' in line:
            self.flags.add('ca')
        if 'API 加載完成' in line:
            self.flags.add('api')
        if line.strip() == '-------------- OnDisconnected() --------------':
            self.flags.add('trade_disconnected')
        if self.on_marker:
            for marker in ('login', 'ca', 'api'):
                if marker in self.flags - previous:
                    self.on_marker(marker)
        line = self.redact(line)
        if line.strip():
            self.emit(line[:1000])

    def redact(self, line):
        line = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', line)
        for secret in sorted(self.secrets, key=len, reverse=True):
            line = line.replace(secret, '••••')
        if re.search(r'(?i)(password|person_pwd|person_id|密碼|身分證|憑證密碼)\s*[:=]', line):
            line = '驗證資訊已隱藏'
        line = re.sub(r'\b[A-Z][12]\d{8}\b|\d{7,}', '••••', line)
        line = ''.join(c for c in line if c >= ' ' or c == '\t')
        return line

    def flush(self):
        pass  # print flush can occur midway through a secret.

    def finish(self):
        with self.lock:
            if self.buffer:
                self._line(self.buffer)
                self.buffer = ''


class SDKSession:
    def __init__(self, *, sdk_factory=None, on_progress=None, diagnostic_runtime=None, should_stop=None):
        self.should_stop = should_stop or (lambda: False)
        self.sdk_factory = sdk_factory
        # Process-scoped verification guard, inherited by supervised engine restarts.
        # The HTTP/UI surface cannot remove it during this session.
        self.read_only = os.environ.get('SUPERPY_WORKBENCH_READ_ONLY') == '1'
        self.blocked_mutations = 0
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='superpy-io')
        self.events = Queue(8192)
        self.lock = threading.RLock()
        self.lines = []
        self.status = 'logged_out'
        self.environment = 'production'
        self.account_key = None
        self.desired_account_key = None
        self.account_label = ''
        self.accounts = {}
        self.account_count = 0
        self.quote_only = False
        self.paper_trading = False
        self.market_clock = None
        self.etf_checks = {}
        self.quote_identity = None
        self.subscription_keys = []
        self.quote_login_generation = None
        self.quote_subscription_failure = None
        self.removed_symbols = set()
        self.api = self.sdk = None
        self.intent = None
        self.watch = set()
        self.market_order_status = {}
        self.last_regular_trades = {}
        self.timed_books = {}
        self._feed_history = {}
        self.generation = 0
        self.dropped = 0
        self.interrupted = set()
        self.call_started = None
        self.call_limit = 90
        self.io_lock = asyncio.Lock()
        self.output = SafeLines(self._line)
        self.on_progress = on_progress
        self.attempt_id = None
        self.attempt_started = None
        self.last_error = None
        self.diagnostic_runtime = diagnostic_runtime
        self.native_failure = None
        self.created_order_days = {}
        self.short_lists = {}
        self.progress = dict(stage='idle', message='尚未登入')

    @property
    def status(self):
        with self.lock:
            return self._status

    @status.setter
    def status(self, value):
        with self.lock:
            # A timed-out native call may still return on the SDK thread.
            # Only a new session/process can establish a usable owner again.
            if getattr(self, '_status', None) != 'unresponsive':
                self._status = value

    def _audit(self, kind, **fields):
        if self.on_progress:
            try:
                self.on_progress(dict(kind=kind, attempt_id=self.attempt_id,
                                     environment=self.environment, **fields))
            except Exception:
                pass  # Diagnostic storage never changes the connection result.

    def _progress(self, stage, message, *, status=None):
        with self.lock:
            if self.status == 'unresponsive':
                return
            if status:
                self.status = status
            self.progress = dict(stage=stage, message=message, at=datetime.now(TZ).isoformat())
        self._line(message)
        self._audit('connection_stage', stage=stage, status=self.status,
                    message=message, elapsed_seconds=round(time.monotonic()-self.attempt_started, 3) if self.attempt_started else 0)

    def _marker(self, marker):
        stages = {'login': ('certificate', '帳密已通過，正在驗證憑證與準備帳務'),
                  'ca': ('initializing_api', '憑證已通過，正在準備券商介面'),
                  'api': ('reading_accounts', '券商介面已載入，正在讀取證券帳號')}
        self._progress(*stages[marker])

    def _line(self, message):
        with self.lock:
            self.lines.append(dict(at=datetime.now(TZ).isoformat(), message=message))
            self.lines = self.lines[-80:]
        self._audit('sdk_output', at=datetime.now(TZ).isoformat(), message=message)

    def public(self):
        with self.lock:
            clock = self.market_clock
            return dict(status=self.status, environment=self.environment,
                        market_clock=clock.status() if clock is not None else None,
                        read_only=self.read_only, blocked_mutations=self.blocked_mutations,
                        account_key=self.account_key, account_label=self.account_label,
                        accounts=[dict(key=key, label=row['label']) for key, row in self.accounts.items()],
                        has_securities=bool(self.accounts), other_account_count=self.account_count-len(self.accounts),
                        quote_only=self.quote_only, subscription_keys=list(self.subscription_keys), watch_limit=WATCH_LIMIT,
                        lines=list(self.lines), subscriptions=sorted(self.watch), watch=sorted(self.watch),
                        generation=self.generation, dropped=self.dropped,
                        progress=dict(self.progress), last_error=self.last_error,
                        native_failure=self.native_failure,
                        elapsed_seconds=round(time.monotonic()-self.attempt_started, 1)
                        if self.attempt_started and self.status in ('logging_in', 'selecting_account', 'reconnecting') else None)

    def note_gap(self, generation):
        with self.lock:
            if generation == self.generation:
                self.interrupted.add('gap')
                self.dropped += 1

    def _event(self, kind, **fields):
        generation = fields.pop('generation', self.generation)
        # Revoke the affected channel immediately, even when the ledger is
        # waiting for inventory or reports and has not drained this event yet.
        with self.lock:
            if generation != self.generation:
                return
            if kind == 'disconnect':
                channel = fields.get('channel', 'trade')
                if channel != 'quote' or self.watch:
                    self.interrupted.add(channel)
            try:
                self.events.put_nowait(dict(kind=kind, generation=generation, **fields))
            except Full:
                self.note_gap(generation)

    def market_now(self, local=None):
        local = local or datetime.now(TZ)
        clock = self.market_clock
        return clock.now(local) if clock is not None else local

    def _raw(self, raw, generation=None):
        fields = ('symbol', 'exchange', 'data_type', 'datetime', 'close', 'volume',
                  'total_volume', 'simtrade', 'status_remarks', 'raise_fall_remarks', 'bid_prices',
                  'bid_volumes', 'ask_prices', 'ask_volumes')
        copied = {}
        for key in fields:
            value = getattr(raw, key, None)
            if key.endswith(('prices', 'volumes')):
                value = list(value) if value is not None else []
            if isinstance(value, datetime):
                value = value.isoformat()
            copied[key] = value
        generation = self.generation if generation is None else generation
        computer = datetime.now(TZ)
        received = self.market_now(computer)
        evidence = raw_exit_market(copied, received)
        book_update = (copied['data_type'] == 1 and copied['exchange'] in ('TWSE', 'OTC'))
        with self.lock:
            if generation != self.generation:
                return
            symbol = copied['symbol']
            updates = {}
            if evidence:
                at, phase = evidence
                matched, changed = self._observe_exit(copied, generation, at, received, phase)
                updates['superseded_match'] = not matched
                if changed:
                    updates['exit_phase'] = (at.isoformat(), phase)
            if book_update:
                remember_exit_book(self.timed_books, copied, received)
                # The ledger must consume the same ordered depth as dispatch.
                updates['exit_book'] = dict(self.timed_books.get(symbol, {}))
            self._event('quote', raw=copied, received_at=received.isoformat(), generation=generation,
                        computer_received_at=computer.isoformat(), **updates)

    def _observe_exit(self, raw, generation, at, received, phase):
        """Record order before filtering. A new connection alone proves no new trade."""
        symbol = raw['symbol']
        prior = self.market_order_status.get(symbol)
        changed = not prior or accept_exit_phase(prior[1], prior[3], at, phase)
        compatible = changed or (at == prior[1] and phase == prior[3])
        flags = quote_flags(raw)
        matched = False
        if raw['data_type'] == 2 and flags and non_indicative_match(flags) and match_volume(raw):
            # A trading restriction can prevent use of an actual print without
            # erasing its sequence. Indicative quotes never establish this order.
            usable = compatible and regular_match(flags)
            matched = self._remember_match(raw, generation if usable else None, at, received)
        if not changed and not matched:
            return False, False
        # When disconnected, further restrictions at the old timestamp narrow
        # the fence without certifying the market on this connection.
        active = not prior or prior[0] == generation or at > prior[1] or matched
        self.market_order_status[symbol] = (generation if active else None, at,
                                            active and phase == 'CONTINUOUS', phase)
        return matched, active and changed

    def _remember_match(self, raw, generation, at, received):
        """Order tied trades by cumulative volume, never by callback arrival."""
        symbol = raw['symbol']
        total = cumulative_volume(raw, match_volume(raw))
        price = Decimal(str(raw['close'])) if generation is not None else None
        recent = self.last_regular_trades.get(symbol)
        if recent:
            if at < recent[1]:
                return False
            if at == recent[1]:
                old_total = recent[4] if len(recent) == 5 else None
                if old_total and total and total < old_total:
                    return False
                if not old_total or not total or total == old_total:
                    # Missing sequence evidence makes the whole tie ambiguous,
                    # in either price direction. Do not reactivate a retired trade.
                    sequence = old_total if old_total and total else None
                    floor = min(price, recent[2]) if price is not None else recent[2]
                    self.last_regular_trades[symbol] = (recent[0], at, floor, recent[3], sequence)
                    return False
        if generation is None:
            # A watermark only. No executable price or short-sale proof.
            self.last_regular_trades[symbol] = (None, at, Decimal(0), at, total)
            return False
        self.last_regular_trades[symbol] = (generation, at, price, received, total)
        return True

    def timed_depth(self, generation, symbols):
        with self.lock:
            if generation != self.generation or self.status not in ('connected', 'quote_only'):
                return {}
            result = {}
            for symbol in symbols:
                status = self.market_order_status.get(symbol)
                book = self.timed_books.get(symbol)
                if (status and status[0] == generation and status[3] == 'CONTINUOUS' and book
                        and book['regular'] and datetime.fromisoformat(book['at']).date() == status[1].date()):
                    result[symbol] = dict(book, phase_at=status[1].isoformat())
            return result

    def _quote_event(self, event, generation):
        code = getattr(event, 'event_code', '')
        event_type = getattr(self.sdk, 'SWEvent', None)
        namespace = getattr(event_type, 'event_code', None)
        status = enum_name(getattr(event, 'status_code', ''))
        failures = {getattr(namespace, name, name) for name in ('DISCONNECTED', 'LOGIN_FAIL')}
        disconnected = (code in failures or enum_name(code) in ('DISCONNECTED', 'LOGIN_FAIL')
                        or status == 'SW_DISCONNECTED')
        if disconnected:
            self._event('disconnect', channel='quote', generation=generation)
        with self.lock:
            if generation != self.generation:
                return
            if disconnected:
                self.quote_login_generation = None
            elif code == getattr(namespace, 'LOGIN_OK', 'LOGIN_OK') or enum_name(code) == 'LOGIN_OK':
                self.quote_login_generation = generation
            elif code == getattr(namespace, 'SUBSCRIBE_FAIL', 'SUBSCRIBE_FAIL') or enum_name(code) == 'SUBSCRIBE_FAIL':
                # The public event contract does not identify a specific symbol.
                self.quote_subscription_failure = (generation, self.market_now().isoformat())

    def quote_subscription_evidence(self):
        with self.lock:
            failure = self.quote_subscription_failure
            return (list(self.subscription_keys),
                    failure[1] if failure and failure[0] == self.generation else None,
                    self.quote_login_generation == self.generation)

    async def call(self, method, *args, limit=45):
        async with self.io_lock:
            if self.status == 'unresponsive':
                error = ControlNotSent if method == 'control_order' else BoundaryError
                raise error('上一個券商呼叫尚未交回控制，不能再送出要求')
            if method == 'login' and self.api is not None and self.status != 'login_failed':
                raise BoundaryError('請先登出目前的連線')
            return await self._call(method, *args, limit=limit)

    async def _call(self, method, *args, limit):
        self.call_started, self.call_limit = time.monotonic(), limit
        attempt = _CancelAttempt(self.call_started + limit) if method == 'control_order' else None

        def close_before_dispatch():
            if attempt is None:
                return False
            with self.lock:
                attempt.closed = True
                return not attempt.started

        def invoke():
            # No SDK call or exception body is recorded before redaction.
            try:
                with redirect_stdout(self.output), redirect_stderr(self.output):
                    if attempt is not None:
                        return self._control_order(*args, attempt=attempt)
                    return getattr(self, '_' + method)(*args)
            finally:
                self.output.finish()
        try:
            # A native timeout remains indeterminate. Do not enqueue another call.
            result = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(self.executor, invoke), limit)
            if method in ('login', 'select', 'recover'):
                self.native_failure = None
            return result
        except asyncio.TimeoutError:
            if close_before_dispatch():
                self._progress('unresponsive', '查詢原單逾時，這次沒有送出撤單。', status='unresponsive')
                raise ControlNotSent('原單查詢逾時，沒有送出撤單') from None
            self._progress('unresponsive', '券商呼叫逾時；結果未明，保留帳本，不重送委託。',
                           status='unresponsive')
            raise BoundaryError('券商呼叫尚未交回控制，等待監督程序恢復') from None
        except Exception as error:
            details = failure_details(error, phase='sdk_' + method, module='kgisuperpy', redact=self.output.redact)
            if details['category'] in ('application_control', 'dependency_load'):
                self.native_failure = (capture_failure(error, self.diagnostic_runtime,
                    phase='sdk_' + method, module='kgisuperpy', redact=self.output.redact)
                    if self.diagnostic_runtime else details)
                self._audit('native_load_failure', evidence=self.native_failure)
            if method == 'login':
                self.status = 'login_failed'
            elif method == 'logout':
                self.status = 'logout_failed'
            elif method == 'select':
                self.status = 'choose_account'
            explanation = str(error) if isinstance(error, BoundaryError) else '券商介面未完成：' + type(error).__name__
            if self.native_failure and details['category'] in ('application_control', 'dependency_load'):
                explanation = self.native_failure['message'] + ' 診斷紀錄：runtime/diagnostics/' + self.native_failure.get('report', '')
            if method in ('login', 'logout', 'select', 'recover', 'quote_login'):
                self.last_error = explanation
                self._progress('failed', explanation)
            else:
                self._line(explanation)
            if close_before_dispatch() and not isinstance(error, ControlNotSent):
                raise ControlNotSent('原單查詢或核對未完成，沒有送出撤單') from None
            if isinstance(error, BoundaryError):
                raise
            self._line('券商介面中斷：' + type(error).__name__)
            raise BoundaryError('券商介面未完成：' + type(error).__name__ + '；保留原結果待核對') from None
        finally:
            close_before_dispatch()
            if self.status != 'unresponsive':
                self.call_started = None

    def _login(self, payload):
        if self.api is not None:
            if self.status == 'login_failed':
                self._logout()
            else:
                raise BoundaryError('請先登出目前的連線')
        person, password = payload.get('person_id', '').strip(), payload.get('password', '')
        environment = payload.get('environment', 'production')
        if not person or not password or environment not in ('test', 'production'):
            raise BoundaryError('請輸入登入資料並選擇測試或正式環境')
        self.attempt_id, self.attempt_started = uuid4().hex, time.monotonic()
        self.lines, self.last_error = [], None
        self.output = SafeLines(self._line, (person, password), on_marker=self._marker)
        self.environment, self.status = environment, 'logging_in'
        self._progress('loading_sdk', '正在載入券商元件；首次開啟可能需要較久')
        # The active redirect also needs the new secrets before construction.
        import sys
        sys.stdout = sys.stderr = self.output
        from .native_runtime import prepare_native
        prepare_native()
        self.sdk = self._load_sdk()
        self._progress('connecting', '正在登入' + ('測試環境' if environment == 'test' else '正式環境') + '，驗證帳密與憑證')
        self.intent = dict(person_id=person, password=password, environment=environment)
        self.quote_identity = identity(person, environment)
        self.api = self.sdk.login(person, password, simulation=environment == 'test')
        if not {'login', 'ca', 'api'} <= self.output.flags:
            if 'trade_disconnected' in self.output.flags and 'login' not in self.output.flags:
                raise BoundaryError('券商連線在登入完成前中斷，未收到登入成功回報')
            raise BoundaryError('登入、憑證或 API 驗證尚未完成，請查看登入進度')
        self._progress('reading_accounts', '登入與憑證已通過，正在讀取證券帳號')
        self._load_accounts()
        if self.accounts:
            self._progress('choose_account', '登入成功，請選擇證券帳號並接收行情', status='choose_account')
        else:
            self._progress('no_securities', '無證券帳號；可使用模擬，無法進行實單操作', status='no_securities')
        return dict(ok=True)

    def _load_accounts(self):
        rows = records(self.api.show_account())
        self.account_count = len(rows)
        accounts = {}
        for row in rows:
            # SDK 2.1.2's public show_account() translates S/F/O to these labels.
            if str(row.get('account_flag', '')).strip() != '證券':
                continue
            account, broker = str(row['account']), str(row['broker_id'])
            key = identity(account, broker)
            accounts[key] = dict(account=account, broker=broker,
                                 label=broker + ' · ••••' + account[-4:])
        self.accounts = accounts
        self.output.secrets += tuple(row['account'] for row in accounts.values())

    def _select(self, key):
        if key not in self.accounts:
            raise BoundaryError('請選擇本次登入取得的證券帳號')
        row = self.accounts[key]
        self.last_error = None
        self._progress('selecting_account', '正在確認選定帳號與準備即時行情', status='selecting_account')
        self.api.set_Account(row['account'])
        info = self.api.login_info()
        if isinstance(info, dict):
            info = info.get('證券', info)
        if not isinstance(info, dict) or str(info.get('account')) != row['account']:
            raise BoundaryError('券商未確認選定帳號，不能接管交易')
        if str(info.get('broker_id', row['broker'])) != row['broker']:
            raise BoundaryError('券商分公司與選定帳號不符')
        self.account_key, self.account_label = key, row['label']
        self.desired_account_key = key
        self.quote_only = False
        self._bind_quotes()
        generation = self.generation
        self.api.Order.set_event(lambda event: self._order_event(event, generation))
        contracts = self._contracts()
        self._progress('connected', '帳號已確認，正在準備商品與原始行情', status='connected')
        return contracts

    def _order_event(self, event, generation):
        # Copy the callback immediately. Canonical execution quantities come from ExecReport.
        fields = ('task', 'status', 'order_id', 'seqno', 'action', 'symbol',
                  'quantity', 'price', 'order_cond', 'odd_lot', 'ts')
        values = {key: enum_name(getattr(event, key, '')) for key in fields}
        if values['status'] == 'Failed':
            values['message'] = self.output.redact(str(getattr(event, 'msg', '') or ''))[:200]
        self._event('reports', generation=generation, report=values)

    def _retire_quotes(self, symbol=None):
        """Keep only negative ordering evidence, never a usable price or permission."""
        for key in ([symbol] if symbol is not None else
                    self.market_order_status.keys() | self.last_regular_trades.keys() | self.timed_books.keys()):
            phase = self.market_order_status.get(key)
            if phase:
                self.market_order_status[key] = (None, phase[1], False, phase[3])
            trade = self.last_regular_trades.get(key)
            if trade:
                total = trade[4] if len(trade) == 5 else None
                self.last_regular_trades[key] = (None, trade[1], Decimal(0), trade[1], total)
            book = self.timed_books.get(key)
            if book:
                self.timed_books[key] = dict(at=book['at'], regular=False)

    def _bind_quotes(self):
        self.etf_checks.clear()
        with self.lock:
            self.generation += 1
            self.interrupted.clear()
            self._retire_quotes()
            owner = (self.environment, self.quote_identity, self.account_key)
            self.market_order_status, self.last_regular_trades, self.timed_books = (
                self._feed_history.setdefault(owner, ({}, {}, {})))
            self.subscription_keys = []
            self.quote_login_generation = None
            self.quote_subscription_failure = None
        generation = self.generation
        self.api.set_disconnect_cb(lambda: self._event('disconnect', generation=generation, channel='trade'))
        self.api.SWQuote.set_cb(lambda raw: self._raw(raw, generation))
        self.api.SWQuote.set_event(lambda event: self._quote_event(event, generation))

    def _load_sdk(self):
        if self.sdk_factory:
            return self.sdk_factory()
        home = os.environ.get('EXIT_RADAR_BROKER_HOME')
        if home:
            import sys
            from .broker_setup import ready_broker
            directory = ready_broker(home)
            if directory is None:
                raise BoundaryError('請先完成券商元件準備，再登入券商')
            if str(directory) not in sys.path:
                sys.path.append(str(directory))
        return importlib.import_module('kgisuperpy')

    def _quote_login(self):
        if self.accounts:
            raise BoundaryError('已有證券帳號，請明確選定帳號')
        contracts = self._contracts()
        self.quote_only = True
        self._bind_quotes()
        self._progress('quote_only', '無證券帳號，使用即時行情進行本機模擬', status='quote_only')
        return contracts

    @staticmethod
    def _etf_basis(currencies, lots):
        """No currency or lot defaults at the broker boundary."""
        currencies = [str(x).strip().upper() for x in currencies if x is not None and str(x).strip()]
        lots = [x for x in lots if x is not None and str(x).strip()]
        try:
            if (any(c not in ('TWD', 'NTD') for c in currencies)
                    or any(number(n) != 1000 for n in lots)):
                return 'unsupported'
        except (BoundaryError, ArithmeticError):
            return 'unsupported'
        return 'verified' if currencies and lots else 'pending'

    def _verify_etf_lots(self, contracts, symbols, today):
        # SDK 2.1.2 Order.contract normally lacks both fields. Query only a needed
        # symbol, never the whole catalog. Bind successful reads to this connection/day.
        query = getattr(getattr(self.api, 'Order', None), 'TSECreditInfo', None)
        if self.paper_trading or not self.account_key or not callable(query):
            return
        pending = []
        now = time.monotonic()
        for symbol, contract in contracts.items():
            if contract.get('etf_basis') != 'pending':
                continue
            key = (today, self.generation, self.account_key, symbol, contract['reference_date'])
            checked, verified = self.etf_checks.get(key, (None, False))
            if verified:
                contract['etf_basis'] = 'TSECreditInfo'
            elif symbol in symbols and (checked is None or now - checked >= 60):
                pending.append((checked or 0, key))
        if not pending or self.should_stop() or self.status != 'connected':
            return
        _, key = min(pending)
        symbol = key[3]
        try:
            info, = records(query(symbol))
            verified = (str(info.get('StockNo', '')).strip().upper() == symbol
                        and str(info.get('ErrCode', '')).strip() in ('0', '0000', '000000')
                        and self._etf_basis([info.get('Currency')], [info.get('TradeUnit')]) == 'verified')
        except Exception:
            verified = False  # No response or a malformed/ambiguous result is no proof.
        self.etf_checks[key] = (now, verified)
        if verified and (self.generation, self.account_key) == key[1:3] and self.status == 'connected':
            contracts[symbol]['etf_basis'] = 'TSECreditInfo'

    def _contracts(self, exit_symbols=()):
        if self.account_key:
            contracts = self.api.Order.contract('dic')
        else:
            # Public Data surface is initialized at CA login, before account selection.
            rows = records(self.api.Data.get('台股商品檔'))
            contracts = {}
            for row in rows:
                buy = str(row.get('可先買後賣當沖標的')) == 'Y'
                sell = str(row.get('可先賣後買當沖標的')) == 'Y'
                banned = str(row.get('當日禁止當沖標的')) == 'Y'
                symbol = str(row.get('股票代號', '')).strip()
                contracts[symbol] = dict(name=row.get('股票名稱', symbol), update_date=str(row.get('日期', '')),
                    bull_limit=row.get('次日漲停價', 0), bear_limit=row.get('次日跌停價', 0),
                    ref_price=row.get('次日開盤參考價', 0),
                    **{k: row[k] for k in ('交易幣別', 'currency', 'Currency', '交易單位',
                                           'lot_size', 'unit_shares', 'TradeUnit') if k in row},
                    day_trade='No' if banned or not buy else 'Yes' if sell else 'OnlyBuy')
        if not isinstance(contracts, dict):
            raise BoundaryError('未取得當日商品資料')
        result = {}
        for symbol, item in contracts.items():
            symbol = str(symbol).strip().upper()
            product = product_for(symbol)
            if not product:
                continue
            get = lambda key, default=None: item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)
            eligibility = str(get('day_trade', '')).lower()
            both = eligibility in ('yes', 'true', '1')
            long_only = eligibility in ('onlybuy', 'only_buy')
            if product == 'ETF':
                basis = self._etf_basis([get('交易幣別'), get('currency'), get('Currency')],
                                        [get('交易單位'), get('lot_size'), get('unit_shares'), get('TradeUnit')])
                if basis == 'unsupported' or str(get('symbol', symbol)).strip().upper() != symbol:
                    continue
                if self.paper_trading and basis == 'pending':
                    basis = 'paper'  # Local simulation only. Never usable by _create.
            try:
                lo, hi = Decimal(str(get('bear_limit', 0))), Decimal(str(get('bull_limit', 0)))
            except ArithmeticError:
                continue
            if not lo.is_finite() or not hi.is_finite() or not 0 < lo < hi:
                continue
            if product == 'ETF' and (align(lo, True, symbol=symbol) != lo
                                     or align(hi, True, symbol=symbol) != hi):
                continue
            credit_route = all(hasattr(self.sdk.OrderCond, send_condition(condition)) for condition in CREDIT_CONDITIONS)
            result[symbol] = dict(product=product, daytrade=both or long_only, low=str(lo), high=str(hi),
                name=str(get('name', symbol)), reference=str(get('ref_price', 0)),
                reference_date=str(get('update_date', '')),
                eligibility='可先賣後買當沖' if both else '僅可先買後賣當沖' if long_only else '未開放現股當沖',
                entry_conditions={
                    'LONG': ['CASH'] + ([CREDIT_CONDITIONS[0]] if credit_route and both else []) if both or long_only else [],
                    'SHORT': ['CASH_SELLING'] + ([CREDIT_CONDITIONS[1]] if credit_route else []) if both else []},
                exit_conditions={'LONG': ['CASH'] + ([CREDIT_CONDITIONS[1]] if credit_route else []),
                                 'SHORT': ['CASH'] + ([CREDIT_CONDITIONS[0]] if credit_route else [])})
            if product == 'ETF':
                result[symbol]['etf_basis'] = basis
        if not result:
            raise BoundaryError('未取得支援的整股當沖商品')
        today = self.market_now().strftime('%Y%m%d')
        self._verify_etf_lots(result, set(exit_symbols), today)
        missing = sorted(s for s in exit_symbols if s in result and not contract_for_day(result[s], today))
        read_snapshot = getattr(getattr(self.api, 'Data', None), 'get_snapshots', None)
        if missing and callable(read_snapshot):
            try:
                snapshots = read_snapshot(missing)
            except Exception:
                snapshots = {}
            if isinstance(snapshots, dict):
                for symbol in missing:
                    self._apply_snapshot_reference(result[symbol], snapshots.get(symbol), today, symbol=symbol,
                                                   now=self.market_now())
        return result

    @staticmethod
    def _apply_snapshot_reference(contract, snapshot, today, *, symbol=None, now=None):
        if snapshot is None or getattr(snapshot, 'exchange', '') not in ('TWSE', 'OTC'):
            return
        stamp = str(getattr(snapshot, 'datetime', ''))
        if not re.fullmatch(r'\d{14}', stamp) or stamp[:8] != today:
            return
        try:
            observed = datetime.strptime(stamp, '%Y%m%d%H%M%S').replace(tzinfo=TZ)
            if observed > (now or datetime.now(TZ)):
                return
            low, high, reference = (Decimal(str(getattr(snapshot, key, 0))) for key in
                                    ('limit_down', 'limit_up', 'reference_price'))
            if not all(x.is_finite() for x in (low, high, reference)) or not 0 < low <= reference <= high or low >= high:
                return
            if (align(low, True, observed.date(), symbol=symbol) != low
                    or align(high, True, observed.date(), symbol=symbol) != high):
                return
        except (ArithmeticError, ValueError):
            return
        contract.update(low=str(low), high=str(high), reference=str(reference), snapshot_day=today)

    def _subscribe(self, symbols, *, force=False):
        if len(self.watch | set(symbols)) > WATCH_LIMIT:
            raise BoundaryError('監控清單最多 50 檔，請先移除不需要的股票')
        for symbol in symbols:
            if force or symbol not in self.watch:
                self.removed_symbols.discard(symbol)
                self.api.SWQuote.subscribe(symbol, odd=False)
                self.watch.add(symbol)
                self._line('已要求原始行情訂閱：' + symbol)
        self.subscription_keys = list(self.api.SWQuote.get_subscriptions())
        return sorted(self.watch)

    def _unsubscribe(self, symbol):
        was_watched = symbol in self.watch
        self.watch.discard(symbol)
        self.removed_symbols.add(symbol)
        with self.lock:
            self._retire_quotes(symbol)
        try:
            self._subscriptions()
        except Exception:
            if was_watched:
                self.watch.add(symbol)
            self.removed_symbols.discard(symbol)
            raise
        self._line('已移除行情訂閱：' + symbol)
        return dict(ok=True)

    def _subscriptions(self):
        keys = list(self.api.SWQuote.get_subscriptions())
        for key in keys:
            if str(key).split('.', 1)[-1] in self.removed_symbols:
                self.api.SWQuote.unsubscribe(key)
        self.subscription_keys = list(self.api.SWQuote.get_subscriptions())
        return list(self.subscription_keys)

    def _recover(self):
        if not self.intent or not (self.desired_account_key or self.quote_only):
            raise BoundaryError('本次連線沒有可恢復的登入意圖')
        key, watch = self.desired_account_key, sorted(self.watch)
        self.status = 'reconnecting'
        if self.api is None:
            self._login(self.intent)
        else:
            self.api.SWQuote.unsubscribe_all()
            self.output.flags.clear()
            self.api.login()
            if not {'login', 'ca', 'api'} <= self.output.flags:
                raise BoundaryError('重新登入尚未完成驗證，繼續退避重試')
        self._load_accounts()
        contracts = self._quote_login() if self.quote_only else self._select(key)
        # Desired coverage survives a failure halfway through native subscriptions.
        # Every recovery starts a fresh native subscription generation, including retries.
        self._subscribe(watch, force=True)
        return contracts

    def _inventory(self):
        rows = records(self.api.Account.InventorySum('B'))
        return {str(row['Symbol']).strip(): number(row['NETQTY0'])
                for row in rows if str(row.get('Symbol', '')).strip()}

    def _reports(self):
        rows = records(self.api.Account.ExecReport())
        selected = self.accounts[self.account_key]
        order_rows = records(self.api.Account.OrderReport())
        dated = {}
        new_orders = {}
        safe_order_rows = []
        allowed = ('OrderNo', 'StockID', 'Side', 'TradeDate', 'OrdLot', 'OrderFunc', 'Qty',
                   'AfterQty', 'Price', 'PriceFlagN', 'OrdClass', 'TimeInForceN', 'ErrCode',
                   'ReportTimeN', 'ReportTime', 'CNTN', 'CNT')
        for row in order_rows:
            mismatches = {}
            for field, expected in (('Account', selected['account']), ('BrokerId', selected['broker'])):
                value = row.get(field)
                if value is None:
                    continue
                actual = str(value)
                if actual != expected:
                    mismatches[field] = dict(value_type=type(value).__name__, length=len(actual),
                                             expected_length=len(expected), trim_matches=actual.strip() == expected.strip())
            if mismatches:
                self._audit('report_account_mismatch', source='OrderReport', fields=mismatches)
                raise BoundaryError('委託回報帳號與選定帳號不同（' + '、'.join(mismatches) + '）')
            key = (str(row.get('OrderNo', '')), str(row.get('StockID', '')), str(row.get('Side', '')))
            value = str(row.get('TradeDate', ''))
            if str(row.get('OrdLot', '')) == '0' and len(value) == 8 and value.isdigit():
                dated.setdefault(key, set()).add(value)
            public_row = {key: value for key, value in row.items() if key in allowed}
            restriction = exit_restriction(row)
            if restriction:
                public_row['exit_restriction'] = restriction
            reference = short_sale_reference(row)
            if reference:
                public_row['short_sale_reference'] = reference
            if str(row.get('OrdLot', '')) == '0' and row.get('OrderFunc') == 'I':
                if key[0]:
                    new_orders.setdefault(('order', *key), []).append(public_row)
                sequences = {str(row.get(field) or '') for field in ('CNTN', 'CNT')} - {''}
                for sequence in sequences:
                    new_orders.setdefault(('sequence', sequence, *key[1:]), []).append(public_row)
            safe_order_rows.append(public_row)
        trades = self.api.Order.get_trades(True)
        if trades is None:
            raise BoundaryError('未取得原委託清單')
        values, pending = [], [trades]
        for _ in range(20000):
            if not pending:
                break
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(reversed(value))
            elif hasattr(value, 'order') and hasattr(value, 'order_status'):
                values.append(value)
            else:
                raise BoundaryError('原委託快取包含無法解析的項目')
        if pending:
            raise BoundaryError('原委託快取超過可處理範圍')
        normalized = []
        for trade in values:
            order, status = trade.order, trade.order_status
            from .working_orders import price_text
            operations = getattr(trade, 'operations', None) or ()
            order_id = str(order.order_id) if order.order_id else None
            name = getattr(order, 'name', '')
            symbol, side = str(order.symbol), 'B' if enum_name(order.action) == 'Buy' else 'S'
            dates = dated.get((order_id, symbol, side), set())
            local_day = self.created_order_days.get((self.account_key, order_id, name))
            new_order, sequence, isolated = _new_order_evidence(trade)
            failure = not order_id and isolated and enum_name(new_order.status) == 'Failed'
            message = self.output.redact(str(getattr(new_order, 'msg', '') or ''))[:200] if new_order else ''
            identity = ('order', order_id, symbol, side) if order_id else ('sequence', sequence, symbol, side)
            matched_rows = new_orders.get(identity, ())
            # A matching request sequence is not a confirmed exchange order.
            # Only prepare_reports can bind a no-ID rejection to a local attempt.
            trade_day = next(iter(dates)) if len(dates) == 1 else (local_day if local_day and (not dates or local_day in dates) else '')
            if not order_id:
                trade_day = ''
            status_name = enum_name(status.status)
            rejected = {(row['short_sale_reference'], str(row.get('Qty') or '')) for row in matched_rows
                        if row.get('short_sale_reference') and (not order_id or
                            trade_day and str(row.get('TradeDate')) == trade_day)}
            short_reference, rejected_qty = None, ''
            if (len(rejected) == 1 and status_name in ('None', 'Pending', 'Failed')
                    and (order_id or isolated)):
                short_reference, rejected_qty = next(iter(rejected))
                status_name = 'Failed'
                if not order_id:
                    # This route still requires consistent rejection reports.
                    failure = True
            if failure:
                status_name = 'Failed'
            normalized.append(dict(broker_id=str(order.order_id) if order.order_id else None, name=getattr(order, 'name', ''),
                day=trade_day, sequence=sequence, failure=failure, message=message,
                                   has_report=bool(matched_rows),
                day_source='broker_report' if len(dates) == 1 else 'local_create' if trade_day else 'unconfirmed',
                symbol=str(order.symbol), side=enum_name(order.action), lot=enum_name(order.odd_lot),
                status=status_name,
                filled=sum(number(deal.quantity) * 1000 for deal in status.deals),
                quantity=number(getattr(status, 'modified_quantity', None)
                                or getattr(order, 'quantity', 0) or rejected_qty or 0) * 1000,
                price=price_text(getattr(status, 'modified_price', None) or getattr(order, 'price', '')),
                price_type=enum_name(getattr(order, 'price_type', 'LMT' if order_id else '')),
                tif=enum_name(getattr(order, 'time_in_force', 'ROD' if order_id else '')),
                condition=enum_name(getattr(order, 'order_cond', 'CASH' if order_id else '')),
                short_sale_reference=short_reference,
                explicit_cancel=any(enum_name(op.task) == 'CancelOrder' and enum_name(op.status) == 'Success'
                                    for op in operations),
                price_confirmed=bool(operations and enum_name(operations[-1].task) == 'UpdatePrice'
                                     and enum_name(operations[-1].status) == 'Success')))
        fills = []
        day = self.market_now().strftime('%Y%m%d')
        for row in rows:
            selected = self.accounts[self.account_key]
            if row.get('Account') is not None and str(row['Account']) != selected['account']:
                raise BoundaryError('成交回報帳號與選定帳號不同')
            if row.get('BrokerId') is not None and str(row['BrokerId']) != selected['broker']:
                raise BoundaryError('成交回報分公司與選定帳號不同')
            if str(row.get('OrdLot', '')) != '0':
                continue
            if str(row.get('TradeDate', '')) != day:
                continue
            sequence = row.get('MarketNoN') or row.get('MarketNo')
            if not sequence and self.environment == 'production':
                raise BoundaryError('正式成交缺少市場成交序號，不能用下單序號猜測逐筆成交')
            # Controlled/legacy samples without market IDs remain identifiable only
            # when the source explicitly supplied a unique legacy execution key.
            sequence = sequence or row.get('execution_id') or row.get('CNTN') or row.get('CNT')
            if not sequence:
                raise BoundaryError('成交回報缺少穩定序號，保留原委託待核對')
            fills.append(dict(broker_id=str(row['OrderNo']), symbol=str(row['StockID']),
                id=str(row['TradeDate']) + ':' + str(sequence), side=str(row['Side']),
                shares=number(row['DealQty']) * 1000, price=str(row['Price']), day=day,
                source_time=str(row.get('ReportTimeN') or row.get('ReportTime') or ''),
                order_class=str(row['OrdClass']) if row.get('OrdClass') is not None else None))
        return dict(trades=normalized, fills=fills, order_rows=safe_order_rows)

    def _working_orders(self, reports=None):
        from .working_orders import make_view
        if self.status != 'connected' or not self.account_key:
            raise BoundaryError('尚未選定可查詢在途委託的證券帳號')
        reports = reports or self._reports()
        rows = reports.get('order_rows') if 'order_rows' in reports else self.api.Account.OrderReport()
        return make_view(self, reports, rows, now=self.market_now())

    def _check_control_owner(self, payload):
        if (self.should_stop() or payload.get('account_key') != self.account_key or payload.get('generation') != self.generation
                or self.status != 'connected'):
            raise ControlNotSent('帳號或連線已變更，請重新讀取在途委託')

    def _inspect_control(self, payload):
        self._check_control_owner(payload)
        view = self._working_orders()
        row = next((r for r in view['orders'] if r['broker_id'] == payload.get('broker_id')), None)
        if row and row['symbol'] in view.get('symbol_issues', {}):
            raise ControlNotSent('同標的原單身分待核對，沒有送出操作')
        if not row or row['terminal'] or not row['can_cancel']:
            raise ControlNotSent('原單已了結或未取得可信剩餘量，沒有送出操作')
        if row['revision'] != payload.get('revision'):
            raise ControlNotSent('原單狀態已更新，請重新查看成交與剩餘量')
        if payload.get('action') != 'cancel' or 'price' in payload:
            raise ControlNotSent('在途委託只提供撤單')
        return row

    def _assert_writable(self, *, needs_feed=False):
        if 'trade' in self.interrupted or 'gap' in self.interrupted or needs_feed and 'quote' in self.interrupted:
            raise ControlNotSent('通道已中斷或接收佇列有缺口，等待重新連線與核對')
        if self.read_only:
            self.blocked_mutations += 1
            raise ControlNotSent('本次為唯讀驗證；禁止送單、改單及撤單')

    @staticmethod
    def _check_trigger_time(value, now):
        """A trade is a cause, not a lease. A clock correction can put it ahead of us."""
        try:
            at = datetime.fromisoformat(value)
            at = at.astimezone(TZ) if at.tzinfo else None
        except (TypeError, ValueError, OverflowError):
            at = None
        if at is None or at.date() != now.date():
            raise ControlNotSent('無法確認當日觸發成交時間，尚未送出')
        if at > now:
            raise MarketExitDeferred('UNKNOWN', now, not_before=at)

    @staticmethod
    def _cancel_in_window(now, day, timing):
        clock = now.time()
        if now.strftime('%Y%m%d') != day or not MARKET_OPEN <= clock < MARKET_CLOSE:
            return False
        reason = timing['reason']
        if reason == 'STOP_TRIGGER':
            try:
                SDKSession._check_trigger_time(timing.get('trigger_at'), now)
            except ControlNotSent:
                return False
            return True
        if reason == 'ENTRY_CUTOFF':
            return clock >= market_time.fromisoformat(timing['cutoff'])
        if reason == 'CLOSING_HANDOFF':
            return clock >= CLOSING_START
        if reason in ('TIMED_REPRICE', 'NO_FILL_REPRICE'):
            if clock >= CLOSING_START:
                return False
            age = (now - datetime.fromisoformat(timing['progress_at'])).total_seconds()
            if age < timing['interval']:
                return False
        if reason in ('TIMED_REPRICE', 'FORCE'):
            return market_time.fromisoformat(timing['force']) <= clock < CLOSING_START
        return reason == 'NO_FILL_REPRICE' and clock < market_time.fromisoformat(timing['force'])

    def _control_order(self, payload, *, attempt=None):
        self._assert_writable()
        row = self._inspect_control(payload)
        # A final report read can block. Re-check authority *after* it returns.
        cancel, native = self.api.Order.cancel_order, payload['broker_id']
        with self.lock:
            self._assert_writable()
            self._check_control_owner(payload)
            if (payload.get('timing', {}).get('reason') == 'STOP_TRIGGER'
                    and 'quote' in self.interrupted):
                raise TimedExitDeferred('行情連線中斷，未送出原進場單撤單')
            now = self.market_now()
            if (not attempt or attempt.closed or attempt.started or time.monotonic() >= attempt.deadline
                    or row.get('day') != now.strftime('%Y%m%d')):
                raise ControlNotSent('撤單已過期，請重新查看當日委託')
            if payload.get('timing') and not self._cancel_in_window(now, row['day'], payload['timing']):
                raise TimedExitDeferred('出場時段已變更，未送出原進場單撤單')
            attempt.started = True
        # Release the lock before native I/O. A timeout here is indeterminate.
        cancel(native)
        return dict(requested=True)  # Exchange outcome is confirmed by subsequent reports.

    def _query_reports(self):
        if not self.account_key or self.status != 'connected':
            raise BoundaryError('沒有選定的證券帳號，無法查詢券商委託與成交')
        selected = self.accounts[self.account_key]
        def sequence_id(value):
            # Numeric coercion has already lost any leading zeroes. Never reconstruct them.
            if (isinstance(value, str) and value.strip().lower() not in ('nan', 'nat', 'none', 'null')
                    and re.fullmatch(r'[A-Za-z0-9]{1,64}', value.strip())):
                return value.strip()
            return ''

        def clean(rows, fill=False):
            output = []
            for row in rows:
                if row.get('Account') is not None and str(row['Account']) != selected['account']:
                    raise BoundaryError('回報帳號與目前選定帳號不同')
                if row.get('BrokerId') is not None and str(row['BrokerId']) != selected['broker']:
                    raise BoundaryError('回報分公司與目前選定帳號不同')
                lot = str(row.get('OrdLot', ''))
                cnt, cntn = sequence_id(row.get('CNT')), sequence_id(row.get('CNTN'))
                flag = str(row.get('PriceFlagN', '')).strip()
                output.append(dict(order_id=str(row.get('OrderNo', '')), symbol=str(row.get('StockID', '')),
                    side=str(row.get('Side', '')), price=str(row.get('Price', '')),
                    quantity=str(row.get('DealQty' if fill else 'Qty', '')),
                    unit='股' if lot in ('1', '4') else '張' if lot in ('0', '2') else '原始單位',
                    lot=lot, condition=str(row.get('OrdClass', '')), tif=str(row.get('TimeInForceN', '')),
                    kind='F' if fill else str(row.get('OrderFunc', '')),
                    day=str(row.get('TradeDate', '')), at=str(row.get('ReportTime', '')),
                    # Keep the old combined label for display. A missing table scalar
                    # may have no truth value. Display conversion never supplies evidence.
                    sequence=sequence_id(str(row.get('CNTN'))) or sequence_id(str(row.get('CNT'))),
                    cnt=cnt, cntn=cntn, price_flag=flag if flag in ('1', '2') else '',
                    code=str(row.get('ErrCode', '')), message=self.output.redact(str(row.get('ErrMsg', '')))))
            return output
        orders = clean(records(self.api.Account.OrderReport()))
        fills = clean(records(self.api.Account.ExecReport()), True)
        return dict(account_key=self.account_key, account_label=self.account_label, environment=self.environment,
                    read_at=self.market_now().isoformat(), orders=orders[-1000:], fills=fills[-1000:],
                    order_count=len(orders), fill_count=len(fills), row_limit=1000,
                    source='SDK 目前保存的券商回報；讀取時間不等於回報發生時間')

    @staticmethod
    def _short_reference(reports, symbol, day, planned):
        refs = [Decimal(row['short_sale_reference']) for row in reports['order_rows']
                if row.get('short_sale_reference') and str(row.get('TradeDate')) == day
                and str(row.get('StockID')) == symbol]
        if planned:
            refs.append(Decimal(planned))
        return max(refs, default=None)

    @staticmethod
    def _short_trade_valid(trade, generation, proof, reference, now, max_age):
        if not trade or len(trade) not in (4, 5) or trade[0] != generation or not proof:
            return False
        witnessed = datetime.fromisoformat(proof)
        received = trade[3]
        return (witnessed.date() == trade[1].date() == now.date()
                and witnessed <= trade[1] <= now
                and 0 <= (received - trade[1]).total_seconds() <= max_age
                and trade[2] >= reference)

    def _create(self, cmd, known_inventory, expected_inventory, connection, owned_orders, prior_imports=None):
        self._assert_writable(needs_feed=True)
        # Re-query immediately at the effect boundary. The book does not own other apps' orders.
        if self.status != 'connected' or connection != (self.generation, self.account_key):
            raise ControlNotSent('券商連線未恢復，未送出委託')
        entering = cmd['purpose'] == 'ENTRY'
        if not entering and cmd['tif'] != 'ROD':
            raise ControlNotSent('自動出場僅允許 ROD，原單未送出')
        symbol = cmd['symbol']
        credit = cmd['order_cond'] in CREDIT_CONDITIONS
        book = position_key(symbol, credit=credit)
        timed = cmd['exit_stage'] if cmd.get('exit_stage') in ('FORCE', 'CLOSING') else None
        protective = not timed and cmd['purpose'] in ('STOP_ROD', 'MARKET_ROD', 'EXTREME')
        try:
            contract = self._contracts(() if entering else (symbol,)).get(symbol)
        except Exception:
            raise ControlNotSent('讀取送單前商品資料失敗，沒有送出委託') from None
        trade_date = self.market_now().date()
        day = trade_date.strftime('%Y%m%d')
        if (product_for(symbol) == 'ETF'
                and (contract or {}).get('etf_basis') not in ('verified', 'TSECreditInfo')):
            raise ControlNotSent('ETF 幣別或每張單位數待確認，沒有送出委託')
        if not contract_for_day(contract, day, exit_only=not entering):
            raise ControlNotSent('未取得今日當沖資格與漲跌停資料，沒有送出委託')
        if entering and cmd['order_cond'] not in contract['entry_conditions'][cmd['side']]:
            raise ControlNotSent('當日商品不允許所選方向與交易別，沒有送出委託')
        side = cmd['side']
        position_side = side if entering else ('SHORT' if side == 'LONG' else 'LONG')
        if credit:
            pair = trade_conditions(position_side, credit=True)
            approved = contract['entry_conditions' if entering else 'exit_conditions'][position_side]
            if cmd['order_cond'] != pair[0 if entering else 1] or cmd['order_cond'] not in approved:
                raise ControlNotSent('信用當沖交易別未確認，沒有送出委託')
            if book not in expected_inventory:
                raise ControlNotSent('未取得獨立信用帳本餘量，沒有送出委託')
            available = expected_inventory[book] * (1 if position_side == 'LONG' else -1)
            if not entering and cmd['shares'] > available:
                raise ControlNotSent('信用出場股數超過核對餘量，沒有送出委託')
        try:
            if credit:
                reports = self._reports()
                view = self._working_orders(reports)
                fills = classify_credit_fills(reports, prior_imports or {})
                current, credit_conflicts = credit_report_balances(fills, day)
            else:
                view = self._working_orders()
                current = self._inventory()
        except Exception:
            raise ControlNotSent('讀取送單前成交、庫存或在途委託失敗，沒有送出委託') from None
        if symbol in view.get('symbol_issues', {}):
            raise ControlNotSent('同標的原單身分待核對，沒有送出委託')
        if credit:
            if symbol in credit_conflicts or current.get(book, 0) != expected_inventory[book]:
                raise ControlNotSent('當日信用成交與策略帳本不符，先核對，沒有送出委託')
        elif any(current.get(key, 0) - known_inventory.get(key, 0) != qty
                 for key, qty in expected_inventory.items()):
            raise ControlNotSent('券商庫存與策略帳本不符，先核對，沒有送出委託')
        price_type = cmd.get('price_type', 'LMT')
        if opposite_in_flight(view['orders'], symbol, position_side, owned_orders, credit=credit):
            raise ControlNotSent('同標的有其他平台反向在途委託，沒有送出委託')
        if entering:
            qty = current.get(book, 0)
            if (cmd['side'] == 'LONG' and qty < 0) or (cmd['side'] == 'SHORT' and qty > 0):
                raise ControlNotSent('同標的券商庫存與進場方向衝突，沒有送出委託')
        if price_type == 'LMT' and contract.get('product') == 'ETF' and (
                align(cmd['price'], True, trade_date, symbol=symbol) != Decimal(cmd['price'])):
            raise ControlNotSent('委託價格不符合 ETF 跳動檔位，沒有送出委託')
        if price_type == 'LMT' and not Decimal(contract['low']) <= Decimal(cmd['price']) <= Decimal(contract['high']):
            raise ControlNotSent('委託價格超出當日漲跌停範圍，沒有送出委託')
        short_reference = sell_minimum = None
        closing_floor = False
        if cmd['order_cond'] == 'SHORT_DayTrade':
            lists = self.short_lists
            daily = daily_rule(lists, symbol, day, contract)
            if daily['status'] == 'BANNED':
                raise ControlNotSent('今日暫停融券賣出，沒有送出委託')
            if daily['status'] == 'UNKNOWN':
                raise ControlNotSent('當日融券限制尚未確認，沒有送出委託')
            planned = cmd.get('short_sale_reference')
            strict = self._short_reference(reports, symbol, day,
                                           planned if cmd.get('short_sale_strict', True) else None)
            rule = effective_rule(dict(contract, short_sale=daily), symbol, trade_date, strict)
            if rule:
                sell_minimum = minimum_price(rule, trade_date, symbol)
                if price_type != 'LMT' or Decimal(cmd['price']) < sell_minimum:
                    if rule['strict'] and not entering:
                        raise ShortSaleDeferred(rule['reference'])
                    raise ControlNotSent('融券限價不得低於 ' + str(sell_minimum))
                if not entering:
                    short_reference = Decimal(rule['reference'])
                    closing_floor = timed == 'CLOSING' and not rule['strict']
                    if not planned or Decimal(planned) != short_reference or (
                            not closing_floor and not cmd.get('short_sale_trade_at')):
                        if rule['strict']:
                            raise ShortSaleDeferred(rule['reference'])
                        raise ControlNotSent('平盤限制已更新，須重新核對出場價格')
        price = float(cmd['price']) if price_type == 'LMT' else getattr(self.sdk.PriceType, price_type)
        kwargs = dict(action=self.sdk.Action.Buy if cmd['side'] == 'LONG' else self.sdk.Action.Sell,
            symbol=cmd['symbol'], qty=cmd['shares'] // 1000, price=price,
            time_in_force=getattr(self.sdk.TimeInForce, cmd['tif']),
            order_cond=getattr(self.sdk.OrderCond, send_condition(cmd['order_cond'])),
            odd_lot=self.sdk.OddLot.Common, name=cmd['sdk_name'])
        # Quantity, account and eligibility can change during the broker reads.
        # Preserve the chosen limit. Only another pricing decision may change it.
        with self.lock:
            depth = self.timed_depth(connection[0], [symbol]).get(symbol) if timed == 'FORCE' else None
            status = self.market_order_status.get(symbol) if protective else None
            recent = self.last_regular_trades.get(symbol) if short_reference else None
            now = self.market_now()
            clock = now.time()
            if self.status != 'connected' or connection != (self.generation, self.account_key):
                raise ControlNotSent('送出前連線或帳號已變更，沒有送出委託')
            if clock >= MARKET_CLOSE:
                if timed:
                    raise TimedExitDeferred('已過普通交易收盤時段，限定時間出場單尚未送出')
                raise ControlNotSent('已超過一般盤送單時間，沒有送出委託')
            if not timed and not entering and now.date() == trade_date:
                trigger = cmd.get('take_profit_trigger') if cmd['purpose'] == 'TP' else cmd.get('exit_trigger')
                if cmd['purpose'] == 'TP' or trigger is not None:
                    self._check_trigger_time((trigger or {}).get('trade_at'), now)
                if cmd['purpose'] == 'TP' and clock >= min(CLOSING_START, market_time.fromisoformat(cmd['schedule']['force'])):
                    raise TimedExitDeferred('已進入指定出場時段，尚未送出原停利單')
            if protective:
                self._check_exit_market(cmd, connection, now, status)
            if now.date() != trade_date or cmd.get('trade_day') != trade_date.isoformat():
                raise ControlNotSent('送出前交易日已變更，沒有送出委託')
            if clock >= CLOSING_START and (price_type != 'LMT' or cmd['tif'] != 'ROD'):
                raise ControlNotSent('收盤集合競價只接受限價 ROD，沒有送出委託')
            if short_reference and not closing_floor and not self._short_trade_valid(
                    recent, connection[0], cmd.get('short_sale_trade_at'), short_reference,
                    now, cmd['quote_max_age']):
                if not rule['strict']:
                    raise TimedExitDeferred('融券限空，等待新的平盤以上成交')
                raise ShortSaleDeferred(str(short_reference))
            if timed == 'FORCE':
                # A timed exit targets the contra side. A better price still
                # crosses the original limit. A move beyond it invalidates this
                # unsent proposal, never the intent or a broker working order.
                best = timed_best_price(depth, side, now, cmd['quote_max_age'],
                                        contract['low'], contract['high'], symbol=symbol,
                                        minimum_sell=sell_minimum)
                limit = Decimal(cmd['price'])
                if (not market_time.fromisoformat(cmd['schedule']['force']) <= clock < CLOSING_START
                        or best is None or (best > limit if side == 'LONG' else best < limit)):
                    raise TimedExitDeferred('出場時段或最佳一檔已變更，原單尚未送出')
            elif timed == 'CLOSING':
                if clock < CLOSING_START:
                    raise TimedExitDeferred('尚未進入最後一盤，原單尚未送出')
                limit = Decimal(contract['high' if side == 'LONG' else 'low'])
                if sell_minimum:
                    limit = max(limit, sell_minimum)
                if limit != Decimal(cmd['price']):
                    raise ControlNotSent('當日停板價已變更，須核對後再補掛')
            elif not MARKET_OPEN <= clock < (entry_cutoff(cmd['schedule']) if entering else MARKET_CLOSE):
                raise ControlNotSent('送出前已不在適用交易時段，沒有送出委託')
            if cmd['order_cond'] == 'SHORT_DayTrade' and lists is not self.short_lists:
                raise ControlNotSent('限空名單已更新，須重新核對價格')
            self._assert_writable(needs_feed=True)
        trade = self.api.Order.create_order(**kwargs)
        order = getattr(trade, 'order', None)
        broker_id = getattr(order, 'order_id', None)
        if broker_id:
            day = now.strftime('%Y%m%d')
            self.created_order_days = {key: value for key, value in self.created_order_days.items() if value == day}
            self.created_order_days[(self.account_key, str(broker_id), cmd['sdk_name'])] = day
        receipt = dict(broker_id=str(broker_id) if broker_id else None)
        op, sequence, isolated = _new_order_evidence(trade)
        if not broker_id and op and getattr(order, 'name', '') == cmd['sdk_name']:
            receipt['sequence'] = sequence
            if (isolated and enum_name(op.status) == 'Failed'
                    and enum_name(getattr(order, 'price_type', None)) == price_type
                    and str(order.symbol) == symbol and enum_name(order.action) == enum_name(kwargs['action'])
                    and enum_name(order.order_cond) == enum_name(kwargs['order_cond'])
                    and order.quantity == kwargs['qty'] and enum_name(order.odd_lot) == 'Common'
                    and enum_name(order.time_in_force) == cmd['tif']
                    and (price_type != 'LMT' or Decimal(str(order.price)) == Decimal(cmd['price']))):
                receipt['failure'] = self.output.redact(str(getattr(op, 'msg', '') or ''))[:200] or '券商拒絕新單'
            elif sequence and enum_name(op.status) == 'Failed':
                receipt['conflicting_create'] = True
        return receipt

    @staticmethod
    def _check_exit_market(cmd, connection, now, status):
        clock = now.time()
        phase, at = 'UNKNOWN', now
        if CLOSING_START <= clock < MARKET_CLOSE:
            phase = 'LIMIT_ROD'
        elif MARKET_OPEN <= clock < CLOSING_START and status and status[0] == connection[0]:
            at = status[1]
            phase = observed_exit_phase(status[3], at, now)
        valid = phase == 'CONTINUOUS' or phase == 'LIMIT_ROD' and cmd['purpose'] == 'EXTREME'
        if not valid:
            raise MarketExitDeferred(phase, at)
        if cmd['purpose'] == 'STOP_ROD':
            # An accepted trigger has no second countdown during broker I/O.
            # A reversed clock or a different day can invalidate the source.
            observed = datetime.fromisoformat(cmd['quote_at'])
            cited = datetime.fromisoformat(cmd.get('quote_depth_at', cmd['quote_at']))
            if (observed.date() != now.date() or cited.date() != now.date()
                    or not cited <= observed <= now):
                raise MarketExitDeferred('UNKNOWN', now)

    def _cancel(self, broker_id, connection, expected=None, timed=None):
        self._assert_writable()
        if self.status != 'connected' or connection != (self.generation, self.account_key):
            raise ControlNotSent('券商連線或帳號已變更，沒有送出撤單')
        if not broker_id:
            raise BoundaryError('原委託單號尚未確認，不能猜測或重送')
        short_exit = timed and (timed.get('short_sale_exit') or timed.get('short_sale_reference'))
        if short_exit:
            reports = self._reports()
            view = self._working_orders(reports)
        else:
            view = self._working_orders()
        if expected:
            candidate = [row for row in view['orders'] if row['broker_id'] == broker_id]
            if len(candidate) != 1 or any(candidate[0].get(k) != v for k, v in expected.items()) or candidate[0].get('issue'):
                return dict(ok=False, recheck=True)
        if any(row['broker_id'] == broker_id and row['day'] == view['day'] and row['terminal']
               and not row.get('issue') for row in view['orders']):
            return dict(ok=False)  # Reports can become terminal between planning and dispatch.
        reference = None
        if short_exit:
            planned = timed.get('short_sale_reference')
            strict = self._short_reference(reports, expected['symbol'], expected['day'],
                                            planned if timed.get('short_sale_strict', True) else None)
            reference = strict or (Decimal(planned) if planned else None)
        with self.lock:
            if timed:
                symbol = expected['symbol']
                replace = timed['reason'] in ('FORCE', 'TIMED_REPRICE')
                depth = self.timed_depth(connection[0], [symbol]).get(symbol) if replace else None
                recent = self.last_regular_trades.get(symbol) if reference else None
                now = self.market_now()
                retained = dict(ok=False, retained=True, same_price=None)
                if not self._cancel_in_window(now, expected['day'], timed):
                    if timed['reason'] == 'STOP_TRIGGER':
                        self._check_trigger_time(timed.get('trigger_at'), now)
                    return retained
                if short_exit:
                    rule = daily_rule(self.short_lists, symbol, expected['day'], timed)
                    if rule['status'] in ('UNKNOWN', 'BANNED') or (
                            rule['status'] == 'FLOOR' and (not planned or Decimal(planned) < Decimal(rule['reference']))):
                        return retained
                minimum = None
                if reference:
                    minimum = (short_sale_limit(reference, now.date(), symbol=symbol) if strict
                               else align(reference, True, now.date(), symbol=symbol))
                    closing_floor = timed['reason'] == 'CLOSING_HANDOFF' and not strict
                    if (not planned or Decimal(planned) != reference or minimum > Decimal(timed['high'])
                            or not closing_floor and not self._short_trade_valid(
                                recent, connection[0], timed.get('short_sale_trade_at'),
                                reference, now, timed['max_age'])):
                        return retained
                if replace:
                    price = timed_best_price(depth, timed['side'], now, timed['max_age'],
                                             timed['low'], timed['high'], symbol=symbol,
                                             minimum_sell=minimum)
                    if price is None:
                        return retained
                    if timed['reason'] == 'TIMED_REPRICE':
                        if not candidate[0].get('price'):
                            return retained
                        if price == Decimal(candidate[0]['price']):
                            return dict(retained, same_price=str(price))
            if self.status != 'connected' or connection != (self.generation, self.account_key):
                raise ControlNotSent('券商連線或帳號已變更，沒有送出撤單')
            self._assert_writable(needs_feed=bool(timed))
        self.api.Order.cancel_order(broker_id)
        return dict(ok=True)  # Request accepted, not a terminal report.

    def _logout(self):
        self.intent = None  # Revoke automatic reconnect before any cleanup.
        partial = (self.status in ('login_failed', 'logout_failed')
                   and not self.account_key and not self.quote_only)
        self.status = 'logging_out'
        if self.api is not None:
            logout = getattr(self.api, 'logout', None)
            if not callable(logout) and partial:
                logout = self._partial_login_cleanup()
            if not callable(logout):
                self.status = 'logout_failed'
                raise BoundaryError('券商介面未提供清理方法，請關閉工作台後重新開啟')
            if self.account_key or self.quote_only:
                self.api.SWQuote.unsubscribe_all()
            if logout() is False:
                self.status = 'logout_failed'
                raise BoundaryError('券商尚未確認登出，請重試關閉資源')
        self.api = None
        self.account_key = None
        self.account_label = ''
        self.desired_account_key = None
        self.accounts.clear()
        self.created_order_days.clear()
        self.watch.clear()
        with self.lock:
            self._retire_quotes()
            self.market_order_status, self.last_regular_trades, self.timed_books = {}, {}, {}
        self.subscription_keys.clear()
        self.quote_only = False
        self.quote_identity = None
        self.last_error = None
        self._progress('logged_out', '行情已停止，券商連線已登出', status='logged_out')
        return dict(ok=True)

    def _partial_login_cleanup(self):
        # In 2.1.2 the public logout is an alias installed only after trade login.
        # Its implementation also handles the trade and quote resources of a partial login.
        if (type(self.api) is getattr(self.sdk, 'login', None)
                and type(self.api).__module__ == 'kgisuperpy.main'):
            try:
                if metadata.version('kgisuperpy') == '2.1.2':
                    return getattr(self.api, '_logout', None)
            except metadata.PackageNotFoundError:
                pass
        return None

    def close_executor(self):
        self.executor.shutdown(wait=False, cancel_futures=True)


def exit_restriction(row):
    function = row.get('OrderFunc')
    code = str(row.get('ErrCode', '')).strip().upper()
    message = ''.join(str(row.get('ErrMsg', '')).split()).upper().rstrip('！!。')
    if function == 'D' and code == 'T88':
        return 'LIMIT_ROD'
    if function != 'I' or code in ('', '0', '0000', '000000'):
        return None
    if message in ('不接受IOC委託', '此時間不可下市價IOC或市價FOK'):
        return 'MARKET_ROD'
    if message in ('市價單不允許當日有效委託', '市價單不允許當日有效委託(ROD)', '不接受市價委託'):
        return 'LIMIT_ROD'
    return None


def short_sale_reference(row):
    if (str(row.get('ErrCode', '')).strip().upper() != 'MAT0025' or row.get('OrderFunc') != 'I'
            or row.get('Side') != 'S' or str(row.get('OrdClass')) not in ('4', '8')
            or str(row.get('OrdLot')) != '0'):
        return None
    message = ''.join(normalize('NFKC', str(row.get('ErrMsg', ''))).split())
    match = re.fullmatch(r'(?:MAT0025:)?融券賣出單價(?:須|需)(?:>|高於)平盤價[:：]?(\d+(?:\.\d+)?)[。！!]?', message)
    if match:
        reference = Decimal(match[1])
        if reference > 0:
            return format(reference.normalize(), 'f')
    return None


def quote_flags(raw):
    try:
        simtrade, status, trend = (number(raw[key]) for key in
                                 ('simtrade', 'status_remarks', 'raise_fall_remarks'))
    except (ArithmeticError, BoundaryError, KeyError, TypeError):
        return None
    if simtrade in (0, 1) and 0 <= status <= 255 and 0 <= trend <= 255:
        return simtrade, status, trend
    return None


def non_indicative_match(flags):
    simtrade, status, _ = flags
    return simtrade == 0 and not (status & 128)


def regular_match(flags):
    return non_indicative_match(flags) and not (flags[2] & 3)


def match_volume(raw):
    try:
        volume = number(raw['volume'])
        price = Decimal(str(raw['close']))
    except (ArithmeticError, BoundaryError, KeyError, TypeError):
        return 0
    return volume if volume > 0 and price.is_finite() and price > 0 else 0


def cumulative_volume(raw, volume):
    """An optional cumulative count in the same units as this trade."""
    try:
        total = number(raw.get('total_volume'))
    except (ArithmeticError, BoundaryError, TypeError, ValueError):
        return None
    return total if total >= volume > 0 else None


def raw_quote_time(raw, received):
    stamp = str(raw.get('datetime', ''))
    try:
        if 'T' in stamp:
            at = datetime.fromisoformat(stamp)
            return at.replace(tzinfo=TZ) if at.tzinfo is None else at.astimezone(TZ)
        if ':' in stamp:
            return datetime.fromisoformat(received.date().isoformat() + 'T' + stamp).replace(tzinfo=TZ)
        digits = stamp.zfill(9)
        if not stamp or not digits.isdecimal() or len(digits) != 9:
            return None
        return datetime.strptime(received.date().isoformat() + digits, '%Y-%m-%d%H%M%S%f').replace(tzinfo=TZ)
    except ValueError:
        return None


def raw_exit_market(raw, received):
    """A fresh match-group packet can grant permission. A book may only revoke it."""
    group = raw.get('data_type')
    if raw.get('exchange') not in ('TWSE', 'OTC') or group not in (1, 2):
        return None
    flags = quote_flags(raw)
    if group == 1 and (not flags or regular_match(flags)):
        return None
    at = raw_quote_time(raw, received)
    timely = at is not None and 0 <= (received - at).total_seconds() <= 6
    if group == 2 and timely and flags:
        if flags[2] & 3 in (1, 2):
            return at, 'LIMIT_ROD'
        if regular_match(flags) and match_volume(raw):
            return at, 'CONTINUOUS' if flags[1] & 16 else 'LIMIT_ROD'
    if timely:
        return at, 'UNKNOWN'
    return None


def raw_timed_book(raw, received):
    if raw.get('data_type') != 1 or raw.get('exchange') not in ('TWSE', 'OTC'):
        return None
    at = raw_quote_time(raw, received)
    if at is None or not 0 <= (received - at).total_seconds() <= 6:
        return None
    flags = quote_flags(raw)
    regular = bool(flags and regular_match(flags) and flags[1] & 16)
    book = dict(at=at.isoformat(), received_at=received.isoformat(), regular=regular)
    for side in ('bid', 'ask'):
        try:
            book[side] = str(decimal(str(raw[side + '_prices'][0])))
            book[side + '_shares'] = number(raw[side + '_volumes'][0]) * 1000
        except (ArithmeticError, BoundaryError, IndexError, KeyError, TypeError, ValueError):
            book[side], book[side + '_shares'] = '0', 0
    return book


def remember_exit_book(books, raw, received):
    """Keep ordering evidence when a level is revoked, even at a tied timestamp."""
    symbol = raw['symbol']
    last = books.get(symbol)
    previous = datetime.fromisoformat(last['at']) if last else None
    source = raw_quote_time(raw, received)
    if previous and source and source < previous:
        return
    book = raw_timed_book(raw, received)
    if not book:
        # An unreadable or future source cannot order subsequent packets.
        # Invalidate the old level without advancing its time into the future.
        barrier = source if source and source <= received else previous
        if barrier:
            books[symbol] = dict(at=barrier.isoformat(), regular=False)
        return
    if source == previous:
        if not last['regular']:
            return
        # A withdrawal or two different prices at the same timestamp leave
        # this side unordered. The other side may still be fully usable.
        for field in ('bid', 'ask'):
            if (last[field + '_shares'] <= 0 or Decimal(last[field]) <= 0
                    or Decimal(book[field]) != Decimal(last[field])):
                book[field], book[field + '_shares'] = '0', 0
    books[symbol] = book


def raw_trade(event, books, *, on_timestamp_rejection=None):
    """Types have independent timestamps; a type-2 update cannot refresh old depth."""
    raw, received = event['raw'], datetime.fromisoformat(event['received_at'])
    symbol = str(raw.get('symbol', ''))
    if raw.get('exchange') not in ('TWSE', 'OTC'):
        return None
    if number(raw.get('data_type', -1)) == 1:
        if symbol and 'exit_book' in event:
            if event['exit_book']:
                books[symbol] = dict(event['exit_book'])
            else:
                books.pop(symbol, None)
        elif symbol:
            remember_exit_book(books, raw, received)
        return None
    at = raw_quote_time(raw, received)
    if event.get('superseded_match') or at is None or number(raw.get('data_type', -1)) != 2:
        return None
    flags = quote_flags(raw)
    if flags is None or not regular_match(flags):
        return None
    volume = match_volume(raw)
    if not volume:
        return None
    age = (received - at).total_seconds()
    if not 0 <= age <= 6:
        if on_timestamp_rejection is not None:
            on_timestamp_rejection('future' if age < 0 else 'stale')
        return None
    depth = books.get(symbol)
    book = {}
    if depth and depth['regular']:
        observed = datetime.fromisoformat(depth['at'])
        if observed.date() == at.date() and 0 <= (at - observed).total_seconds() <= 6:
            book = depth
    row = dict(symbol=symbol, at=at.isoformat(), price=str(raw['close']),
               bid=book.get('bid', '0'), ask=book.get('ask', '0'),
               bid_shares=book.get('bid_shares', 0), ask_shares=book.get('ask_shares', 0),
               trade_shares=volume * 1000, market_order_allowed=bool(flags[1] & 16))
    total = cumulative_volume(raw, volume)
    if total is not None:
        row['total_volume'] = total
    if book:
        row['depth_at'] = book['at']
    return row
