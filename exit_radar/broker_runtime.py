"""SDK connection, live feeds, separate execution books and automatic recovery."""
import asyncio
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
import os
from queue import Empty
import time
import traceback
from uuid import uuid4

from .trading_time import TZ
from .market_clock import MarketClock
from .short_sales import URLS, daily_rule, fetch_list
from .order_options import send_condition
from .sdk_session import (SDKSession, raw_trade, raw_quote_time, quote_flags,
                          regular_match, match_volume, BoundaryError, ControlNotSent,
                          MarketExitDeferred, ShortSaleDeferred, TimedExitDeferred, contract_for_day)
from .position_engine import (action_blocked, entry_cutoff, exit_reprice_seconds,
                              normalize_schedule, scheduled_cancel_reason, short_sale_restriction, short_sale_wait)
from .external_positions import credit_entry_condition
from .position_accounting import CREDIT_CONDITIONS, is_credit, position_key
from .live_workspace import LiveWorkspace, BrokerWorkspace, SimulatedExitWorkspace
from .workspace import Workspace
from .book_recovery import BookRecovery
from .recording import display_reports
from .market import retry_delay, SymbolPipelines
from .working_orders import OPEN_CONTROLS, cancellation_plan, opposite_in_flight, working_rows


ROUTES = {'/api/login', '/api/select-account', '/api/logout', '/api/mode', '/api/watch', '/api/settings',
          '/api/unwatch', '/api/query-reports', '/api/select-mode', '/api/quote-login',
          '/api/working-orders', '/api/order-control', '/api/book-recovery'}

MONITOR_RECOVERY_ATTEMPTS = 3
MONITOR_RECOVERY_SECONDS = 30
QUOTE_WARNING_SECONDS = 60
MONITOR_STEPS = {
    'load_book': '載入原帳本', 'reference': '更新當日商品資料',
    'subscriptions': '確認行情訂閱', 'reports': '讀取當日成交與原委託',
    'inventory': '讀取券商庫存', 'import_fills': '納管當日成交',
    'working_orders': '讀取未結委託', 'reconcile': '核對部位餘量與出場原單',
    'connection': '恢復券商連線',
}


WORKSPACES = {'paper': LiveWorkspace, 'hybrid': SimulatedExitWorkspace, 'broker': BrokerWorkspace}
ACCOUNT_MODES = ('hybrid', 'broker')


class BrokerRuntime:
    def __init__(self, service, *, sdk_factory=None):
        self.service = service
        self.session = SDKSession(sdk_factory=sdk_factory, on_progress=self._record_session,
                                  diagnostic_runtime=service.runtime, should_stop=service.stop_requested.is_set)
        self.session.paper_trading = service.startup_mode == 'paper'
        self.contracts = {}
        self.books = {}
        self.task = None
        self.feed_task = None
        self.clock_task = None
        self.short_task = None
        self.short_refresh = 0
        self.short_day = None
        self.recovery_due = None
        self.attempt = 0
        self.reports_at = 0
        self.last_timer = 0
        self.stopping = False
        self.needs_reconcile = False
        self.raw_drops = 0
        self.root = service.runtime
        self.pointer = self.root / 'active-book.json'
        self.book_recovery = BookRecovery(self)
        self.report_view = None
        self.working_view = None
        self.report_dirty = False
        self.report_at = 0
        self.report_error = ''
        self.report_observed = None
        self.reference_at = 0
        self.reference_dirty = False
        self.bad_quotes = set()
        self.quote_receipts = {}
        self.monitor_failures = 0
        self.monitor_failure_since = None
        self.monitor_retry_at = 0
        self.monitor_disabled = False
        self.monitor_error = ''
        self.monitor_step = 'load_book'
        self.monitor_failure = None

    def _matches_account(self, work=None):
        session = self.session
        mode = self.service.startup_mode
        principal = session.account_key or session.quote_identity
        if work is None:
            work = self.work
        if not mode or not work or not work.live or not principal:
            return False
        return work.runtime == self.root / 'books' / (mode + session.environment + principal)

    def _owns_live_feed(self, work, generation):
        session = self.session
        return (self.work is work and work.online and self._matches_account()
                and generation == session.generation == work.connection_generation
                and session.status in ('connected', 'quote_only'))

    def monitoring(self):
        session, work = self.session, self.work
        # public() runs on HTTP/UI threads too. SQLite remains engine-owned;
        # availability is projected from the latest published ledger snapshot.
        state = self.service.state or {}
        status, active, message = 'offline', False, '本機模擬；不會送出券商委託'
        paused = (getattr(work, 'book_recovery', {}).get('pending') and self._matches_account(work)
                  and session.status == 'connected')
        if paused:
            status, message = 'disabled', '新帳本已建立，確認恢復前不會自動出場。'
        elif self.monitor_disabled:
            status, message = 'disabled', '自動出場已停用，目前不會自動出場。請重新確認帳號與帳務。'
        elif self.service.startup_mode in ACCOUNT_MODES or (work and work.live):
            if session.status in ('logged_out', 'login_failed', 'logout_failed'):
                status, message = 'waiting_login', '尚未登入，自動出場未啟動'
            elif session.status in ('choose_account', 'no_securities') or not (session.account_key or session.quote_only):
                status, message = 'waiting_account', '請確認證券帳號，自動出場未啟動'
            elif (not self._matches_account() or session.status not in ('connected', 'quote_only')
                  or not work.online or work.connection_generation != session.generation or state.get('run_id') != work.run_id
                  or state.get('account_frozen', state.get('frozen', True))
                  or self.needs_reconcile or self.monitor_failures):
                status, message = 'recovering', '正在恢復帳本與出場監控，目前不會自動出場'
            else:
                active = True
                status = 'degraded' if state.get('symbol_holds') else 'active'
                message = '監控引擎已接續，待核對標的暫停出場' if status == 'degraded' else '帳本、成交與原單已核對，出場監控中'
        ready, verified_status = active, status
        if self.service.startup_mode == 'hybrid' and active:
            message = ('部分標的待核對，其他部位模擬出場監控中' if status == 'degraded'
                       else '真實部位已核對，模擬出場監控中；券商委託唯讀')
        elif self.session.read_only and active:
            status, active = 'read_only', False
            message = '帳本與部位已核對，唯讀監控中；本次禁止送單、改單及撤單'
        return dict(status=status, active=active, ready=ready, verified_status=verified_status,
                    pending_review=deepcopy(work.book_recovery) if paused else None,
                    message=message, reason=self.monitor_error,
                    failure=deepcopy(self.monitor_failure),
                    attempt=self.monitor_failures, max_attempts=MONITOR_RECOVERY_ATTEMPTS,
                    retry_at=time.time() + max(0, self.monitor_retry_at-time.monotonic()) if self.monitor_retry_at else None,
                    account_key=session.account_key, account_label=session.account_label)

    def _reset_monitoring(self):
        self.monitor_failures = 0
        self.monitor_failure_since = None
        self.monitor_retry_at = 0
        self.monitor_disabled = False
        self.monitor_error = ''
        self.monitor_failure = None
        if self.task and self.task.done() and not self.stopping:
            self.task = asyncio.create_task(self._pump())

    def _monitoring_failure(self, error, stage, *, step=None):
        if self.monitor_disabled:
            return
        now = time.monotonic()
        self.monitor_failure_since = self.monitor_failure_since or now
        self.monitor_failures += 1
        failed_step = step or self.monitor_step
        label = MONITOR_STEPS.get(failed_step, stage)
        root = error
        for _ in range(4):
            cause = root.__cause__ or root.__context__
            if cause is None or cause is root:
                break
            root = cause
        detail = self.session.output.redact(str(root))[:300]
        action = '請確認券商連線與選定帳號，再重新確認帳號與帳務。'
        if isinstance(root, KeyError):
            code, reason = 'missing_data', '程式讀取資料時找不到必要欄位或委託對應，並非券商股數核對不符。'
            action = '請保留原帳本與系統訊息，使用修正版重新開啟工作台；不要重送委託。'
        elif isinstance(root, (OSError, TimeoutError)):
            code = 'source_unavailable'
            reason = '原帳本檔案或資料庫目前無法讀取。' if failed_step == 'load_book' else '資料來源目前無法回應，未取得可核實的資料。'
            if failed_step == 'load_book':
                action = '請確認帳本檔案可讀寫，再重新開啟工作台。'
        elif isinstance(error, BoundaryError) or isinstance(root, ValueError):
            code, reason = 'data_validation', self.session.output.redact(str(error))[:200]
        else:
            code, reason = 'processing_error', '程式處理資料時發生錯誤，原單與帳本已保留。'
            action = '請保留系統訊息中的失敗步驟與錯誤位置，使用修正版再恢復。'
        frames = traceback.extract_tb(root.__traceback__)
        source = (os.path.basename(frames[-1].filename) + ':' + str(frames[-1].lineno)) if frames else None
        self.monitor_error = label + '失敗：' + reason
        self.monitor_failure = dict(step=failed_step, label=label, code=code, reason=reason,
                                    action=action, error_type=type(root).__name__, source=source)
        self.monitor_disabled = (self.session.status == 'unresponsive' or self.monitor_failures >= MONITOR_RECOVERY_ATTEMPTS or
                                 now-self.monitor_failure_since >= MONITOR_RECOVERY_SECONDS)
        self.monitor_retry_at = 0 if self.monitor_disabled else now + min(2, .5 * self.monitor_failures)
        self.needs_reconcile = True
        if self._matches_account():
            self.work._send('RECHECK_REQUIRED')
            self.work.recovery.update(phase='disabled' if self.monitor_disabled else 'checking_reports',
                                      message=self.monitoring()['message'])
        if self.work and (not self.work.live or self._matches_account()):
            self.work._log('ALERT', self.monitoring()['message'] + ' ' + self.monitor_error,
                           stage=label, step=failed_step, error_code=code,
                           error_type=type(root).__name__, detail=detail, source=source)

    def _pause_rebuilt(self):
        self._reset_monitoring()
        self.monitor_disabled = self.needs_reconcile = True
        self.work.recovery.update(phase='disabled', message='已重建帳本，等候確認恢復自動出場')

    async def _attach_monitoring(self):
        """Resume the intended account, including after a failed initial attachment."""
        if self.monitor_disabled:
            return False
        self.monitor_failure_since = self.monitor_failure_since or time.monotonic()
        try:
            self.monitor_step = 'load_book'
            if (not self._matches_account() or not self.work.online
                    or self.work.connection_generation != self.session.generation):
                await self._switch_live(self.service.startup_mode)
            if getattr(self.work, 'book_recovery', {}).get('pending'):
                self._pause_rebuilt()
                return False
            self.reports_at = time.monotonic()
            await self._reports()
            ready = (self._matches_account() and self.work.online and not self.work.state['frozen']
                     and not self.needs_reconcile and self.work.connection_generation == self.session.generation
                     and self.session.status in ('connected', 'quote_only'))
            if ready:
                self._reset_monitoring()
            return bool(ready)
        except Exception as error:
            self._monitoring_failure(error, '帳本與出場監控尚未恢復')
            return False

    def _record_session(self, event):
        work = self.work
        if work and (not work.live or self._matches_account(work)):
            work.recorder.emit('broker_session', event)

    @property
    def work(self):
        return self.service.workspace

    def _start_market_clock(self):
        session = self.session
        generation = session.generation

        def connected():
            return (not self.stopping and session.generation == generation
                    and session.status in ('connected', 'quote_only'))

        if (not connected() or self.service.startup_mode not in WORKSPACES
                or session.sdk_factory is not None or self.clock_task is not None):
            return
        # Keep a still-valid fix across a temporary interruption, not across logout.
        clock = session.market_clock = session.market_clock or MarketClock()
        clock.first_check.clear()
        self.clock_task = asyncio.create_task(clock.run(connected))

    async def _activate_market_clock(self):
        if self.clock_task is not None and (self.clock_task.done() or self.clock_task.cancelling()):
            await asyncio.gather(self.clock_task, return_exceptions=True)
            self.clock_task = None
        self._start_market_clock()
        if self.clock_task is not None:
            # The feed is available even when every public time source times out.
            try:
                async with asyncio.timeout(2.2):
                    await self.session.market_clock.first_check.wait()
            except TimeoutError:
                pass

    async def _stop_market_clock(self):
        if self.clock_task is not None:
            self.clock_task.cancel()
            await asyncio.gather(self.clock_task, return_exceptions=True)
            self.clock_task = None
        self.session.market_clock = None

    def restore_book(self):
        if not self.pointer.exists():
            return None
        data = json.loads(self.pointer.read_text(encoding='utf-8'))
        key, mode = data['key'], data['mode']
        if mode not in WORKSPACES or not key.isalnum() or not key.startswith(mode):
            raise ValueError('即時行情帳本識別不符')
        if self.service.startup_mode != mode:
            return None
        return WORKSPACES[mode](self.root / 'books' / key, resume=True, awaiting_login=True)

    def public(self):
        result = self.session.public()
        work = self.work
        if (result['status'] in ('connected', 'quote_only') and self._matches_account(work)
                and work.recovery['phase'] == 'reconnecting' and not self._owns_live_feed(work, result['generation'])):
            result['status'] = 'reconnecting'
        result.update(execution='hybrid' if self.service.startup_mode == 'hybrid' else (
                          'broker' if isinstance(self.work, BrokerWorkspace) else 'paper'),
                      startup_mode=self.service.startup_mode,
                      settings_book_ready=(result['status'] in ('connected', 'quote_only')
                                           and self._matches_account(work)),
                      report_view=deepcopy(self.report_view) if self.report_view and self.report_view['account_key'] == self.session.account_key else None,
                      report_error=self.report_error,
                      working_view=deepcopy(self.working_view) if self.working_view and self.working_view['account_key'] == self.session.account_key else None,
                      order_controls=deepcopy((self.service.state or {}).get('order_controls', [])),
                      quote_source='live' if self.work and self.work.live else 'offline',
                      monitoring=self.monitoring(), multi_account_supported=False,
                      next_retry=self.recovery_due, retry_attempt=self.attempt)
        return result

    def quote_feed(self, snapshot):
        work, session = self.work, self.session
        generation = work.connection_generation
        owns_feed = self._owns_live_feed(work, generation)
        keys, failure_at, logged_in = session.quote_subscription_evidence()
        confirmed = {key.split('.', 1)[1] for key in keys
                     if key.startswith(('TWSE.', 'OTC.')) and key.count('.') == 1} if owns_feed else set()
        watched = set(snapshot['recovery']['desired_subscriptions'])
        held = {unit['symbol'] for unit in snapshot['units'] if unit['position'] > 0}
        symbols = {}
        for symbol in sorted(watched | held):
            receipt = self.quote_receipts.get(symbol, {})
            if not owns_feed or receipt.get('generation') != generation:
                receipt = {}
            last_reject = receipt.get('last_reject_at')
            repeated = receipt.get('consecutive_rejections', 0) >= 2
            recent = last_reject and 0 <= (work.clock - datetime.fromisoformat(last_reject)).total_seconds() <= QUOTE_WARNING_SECONDS
            skew_at = receipt.get('clock_warning_at')
            skew = (max(receipt.get('trade_skew', 0), receipt.get('depth_skew', 0)) >= 2
                    and skew_at and 0 <= (work.clock - datetime.fromisoformat(skew_at)).total_seconds() <= QUOTE_WARNING_SECONDS)
            subscribed = symbol in confirmed or bool(receipt.get('last_packet_at'))
            symbols[symbol] = dict(
                subscription='confirmed' if subscribed else 'unconfirmed',
                last_packet_at=receipt.get('last_packet_at'),
                last_reject_at=last_reject, rejection=receipt.get('rejection'),
                consecutive_rejections=receipt.get('consecutive_rejections', 0),
                timestamp_warning=bool(repeated and recent), clock_warning=bool(skew))
        if owns_feed:
            has_evidence = logged_in or any(row['subscription'] == 'confirmed' for row in symbols.values())
            connection = 'connected' if has_evidence else 'pending'
        else:
            recovering = session.intent and work.recovery['phase'] in ('reconnecting', 'waiting_connection')
            connection = 'recovering' if recovering else 'disconnected'
        unconfirmed = any(symbols[symbol]['subscription'] != 'confirmed' for symbol in watched)
        return dict(connection=connection, symbols=symbols,
                    subscription_failure_at=failure_at if owns_feed and unconfirmed else None)

    def has_custody(self):
        return bool(self.work and (any(u['opened'] > u['closed'] for u in self.work.state['units'].values())
            or any(not (o['terminal'] and o['filled'] == o['terminal_filled']) for o in self.work.state['orders'].values())))

    def _bind(self, work):
        work.on_activity = self.service._activity
        work.should_stop = self.service.stop_requested.is_set
        work.read_timed_depth = self.session.timed_depth

    def _replace(self, work, key=None, mode=None):
        old = self.work
        try:
            if key:
                stage = self.pointer.with_name('active-' + uuid4().hex + '.tmp')
                try:
                    stage.write_text(json.dumps(dict(key=key, mode=mode)), encoding='utf-8')
                    os.replace(stage, self.pointer)
                finally:
                    stage.unlink(missing_ok=True)
            elif self.pointer.exists():
                self.pointer.unlink()
            old.on_activity = None
            old.close()
        except Exception:
            work.close()
            raise
        self._adopt(work)

    def _adopt(self, work):
        self.service.workspace = work
        self._bind(work)
        self.books.clear()
        self.bad_quotes.clear()
        self.quote_receipts.clear()
        self.report_view = self.working_view = None
        self.last_timer = 0
        self.report_dirty = bool(self.session.account_key)
        self.report_at = 0
        self.report_error = ''
        self.report_observed = None

    async def _switch_live(self, mode, *, config=None):
        self.monitor_step = 'load_book'
        session = self.session
        if session.status not in ('connected', 'quote_only') or (mode in ACCOUNT_MODES and not session.account_key):
            raise ValueError('請先登入並選定證券帳號')
        if mode != self.service.startup_mode:
            raise ValueError('本次啟動模式已固定；變更模式請結束後重新啟動')
        key = mode + session.environment + (session.account_key or session.quote_identity)
        same_book = self.work.runtime == self.root / 'books' / key and config is None
        if (not same_book and isinstance(self.work, BrokerWorkspace) and self.has_custody()
                and (self.work.online or config is not None)):
            raise ValueError('目前帳本仍有部位或未結委託，請先完成原帳本的處理')
        factory = WORKSPACES[mode]
        context = dict(execution_model={'paper': 'local_simplified', 'hybrid': 'live_positions_simulated_exit',
                                        'broker': 'broker'}[mode],
                       quote_login_environment=session.environment,
                       trade_environment=session.environment if mode == 'broker' else 'none',
                       quote_source='live_raw', account_key=session.account_key,
                       account_label=session.account_label)
        watch = session.watch if config is not None else set()
        selected = {s: self.contracts[s] for s in watch}
        if config is not None:
            from .position_engine import initial
            initial(config)
        book_root = self.root / 'books' / key
        new_book = config is not None or not (book_root / 'current.json').exists()
        work = self.work if same_book else factory(book_root, reference_data=selected, resume=True,
                                                  new=config is not None, config=config, market_now=session.market_now,
                                                  recording_context=context if new_book else None)
        if not same_book:
            self._replace(work, key, mode)
        desired = work.desired_subscriptions
        await session.call('subscribe', sorted(desired & self.contracts.keys()))
        if session.status not in ('connected', 'quote_only'):
            raise BoundaryError('連線已中斷，等待重新訂閱行情')
        work.set_recording_context(context)
        self._update_reference()
        work.online = True
        if isinstance(work, BrokerWorkspace) and (not same_book or work.connection_generation != session.generation):
            self.books.clear()
            work._send('RECHECK_REQUIRED', clear_quotes=True)
        work.connection_generation = session.generation
        work.subscriptions = set(session.watch)
        work.desired_subscriptions = set(session.watch)
        work.fresh_symbols.clear()
        self.needs_reconcile = True
        if not isinstance(work, BrokerWorkspace):
            # A local model's independent venue does not use account inventory.
            work.reconcile()
        self.service._publish()

    async def _load_short_lists(self, day):
        # Fetch whole public lists independently of the SDK/account thread.
        results = await asyncio.gather(*(asyncio.to_thread(fetch_list, market, day) for market in URLS),
                                       return_exceptions=True)
        return {market: (day.strftime('%Y%m%d'), result) for market, result in zip(URLS, results)
                if isinstance(result, dict)}

    def _poll_short_lists(self, work, now):
        session = self.session
        if self.service.startup_mode != 'broker' or session.sdk_factory is not None:
            return
        day = session.market_now().date()
        if self.short_task is not None and self.short_task.done():
            lists = self.short_task.result()
            self.short_task = None
            self.short_refresh = now + (600 if len(lists) == len(URLS) else 60)
            if session.short_lists != lists:
                session.short_lists = lists
                if session.watch or work.state['units']:
                    self._update_reference()
        # One initial check per date, then only refresh around the trading session.
        market_time = session.market_now().strftime('%H:%M')
        if self.short_task is None and (day != self.short_day or
                                        '08:15' <= market_time < '13:30' and now >= self.short_refresh):
            self.short_day = day
            self.short_task = asyncio.create_task(self._load_short_lists(day))

    def _update_reference(self, *, adding_watch=False):
        if not self.work.live:
            return
        self.monitor_step = 'reference'
        self.work.clock = max(self.work.clock, self.session.market_now())
        symbols = set(self.session.watch) | {u['symbol'] for u in self.work.state['units'].values()}
        self.work.contracts = {s: self.contracts[s] for s in symbols if s in self.contracts}
        if self.service.startup_mode == 'broker':
            today = self.work.clock.strftime('%Y%m%d')
            self.work.contracts = {s: dict(c, short_sale=daily_rule(self.session.short_lists, s, today, c))
                                   for s, c in self.work.contracts.items()}
        self.work.recorder.emit('reference_data', dict(at=self.work.clock.isoformat(), contracts=self.work.contracts))
        state = self.work.state
        day = self.work.clock.date().isoformat()
        current = state['ready'] and state['day'] == day
        # Adding a symbol to a ready paper book must not restart the whole book.
        # A later bootstrap would invalidate trades arriving after subscribe returned.
        extend_paper = (adding_watch and self.service.startup_mode == 'paper' and current
                        and not state['frozen'] and not self.needs_reconcile
                        and self._owns_live_feed(self.work, self.session.generation))
        kind = 'REFERENCE' if extend_paper or (isinstance(self.work, BrokerWorkspace) and current) else 'BOOTSTRAP'
        self.work._send(kind, day=day,
                        contracts=self.work.contracts, disposal=[])
        self.work._drain()
        if not extend_paper:
            self.needs_reconcile = True
        self.reports_at = 0

    def _working_snapshot(self, work, view):
        if isinstance(work, BrokerWorkspace) and self._owns_live_feed(work, view['generation']):
            return dict(view, orders=working_rows(work.state, work.venue, work.run_id, view))
        return dict(view, orders=[dict(r, origin='unverified', can_cancel=False, can_stop=False) for r in view['orders']])

    async def _manual_cancel(self, payload):
        session, work = self.session, self.work
        if self.monitor_disabled:
            raise ValueError('自動交易已停用，請先重新確認帳號與帳務')
        if self.service.startup_mode != 'broker' or not isinstance(work, BrokerWorkspace) or work.simulate_exits:
            raise ValueError('本機模擬不能向券商撤單')
        if payload.get('action') != 'cancel':
            raise ValueError('在途委託只提供撤單，不能改價')
        generation = session.generation
        if payload.get('account_key') != session.account_key or payload.get('generation') != generation:
            raise ValueError('券商帳號或連線已變更，請更新在途委託')
        view = await session.call('working_orders')
        if (not self._owns_live_feed(work, generation) or view['account_key'] != session.account_key
                or view['generation'] != generation or view['environment'] != session.environment):
            raise ValueError('帳本或連線已變更，沒有送出撤單')
        self.working_view = self._working_snapshot(work, view)
        plan = cancellation_plan(payload, work.run_id, self.working_view['orders'])
        results = []
        for index, (row, request) in enumerate(plan):
            if self.service.stop_requested.is_set() or not self._owns_live_feed(work, generation):
                break
            key = f"{self.service.active_id}:{index}"
            if key in work.state.get('order_controls', {}):
                raise ValueError('這次撤單已有紀錄，請重新查詢結果')
            request.update(account_key=session.account_key, generation=generation)
            work._send('ORDER_CONTROL_REQUEST', control_id=key, request=request)
            try:
                # The SDK owner checks the original revision again just before each call.
                await session.call('control_order', dict(action='cancel', account_key=session.account_key,
                                   generation=generation, broker_id=row['broker_id'], revision=row['revision']))
                status, note = 'submitted', '要求已送出，等待券商撤單及成交回報'
            except ControlNotSent:
                status, note = 'not_sent', '原單或連線已變更，沒有送出撤單'
            except Exception:
                status, note = 'unknown', '撤單結果未明，持續查詢，不重新送出'
            work._send('ORDER_CONTROL_RESULT', control_id=key, status=status, message=note)
            work._log('ORDER_CONTROL', note, control_id=key, action='cancel', symbol=row['symbol'],
                      broker_id=row['broker_id'], unit=request['ticket'])
            results.append(dict(broker_id=row['broker_id'], status=status))
            self.reports_at = 0
            if status == 'unknown':
                break
        work._save()
        self.working_view = self._working_snapshot(work, view)
        return dict(results=results, total=len(plan))

    async def handle(self, path, payload):
        session = self.session
        if path == '/api/book-recovery':
            return await self.book_recovery.handle(payload)
        if (path in ('/api/settings', '/api/order-control') and self._matches_account()
                and getattr(self.work, 'book_recovery', {}).get('pending')):
            raise ValueError('請先確認重建後的帳本與監控範圍')
        if (path in ('/api/watch', '/api/unwatch', '/api/order-control')
                and not self._owns_live_feed(self.work, session.generation)):
            raise ValueError('請先開啟目前連線所屬帳本，再操作行情或委託')
        if path == '/api/reconcile':
            if session.status != 'connected':
                raise ValueError('請先恢復券商連線，再核對原單與庫存')
            self._reset_monitoring()
            self.needs_reconcile = True
            if not await self._attach_monitoring():
                return dict(ok=False, pending=True, monitoring=self.monitoring())
            state = self.work.state
            return dict(ok=not state['frozen'] and not state.get('symbol_holds'),
                        pending=sorted(state.get('symbol_holds', {})))
        if path == '/api/working-orders':
            work = self.work
            owner = (session.account_key, session.generation)
            working = await session.call('working_orders')
            if owner != (session.account_key, session.generation):
                raise ValueError('券商帳號或連線已變更，請重新查詢在途委託')
            self.working_view = self._working_snapshot(work, working)
            if self.work is work and self._matches_account(work):
                work.record_review_view('working_review', self.working_view)
            self._settle_controls()
            return dict(ok=True)
        if path == '/api/order-control':
            return await self._manual_cancel(payload)
        if path == '/api/select-mode':
            mode = payload.get('mode')
            if mode not in WORKSPACES or self.service.startup_mode not in (None, mode):
                raise ValueError('本次啟動模式已固定；變更模式請結束後重新啟動')
            if self.service.startup_mode == mode:
                return dict(ok=True, startup_mode=mode)
            if mode == 'hybrid':
                session.read_only = True
            self.service.startup_mode = mode
            session.paper_trading = mode == 'paper'
            restored = self.restore_book()
            if restored and restored.runtime != self.work.runtime:
                self._replace(restored, restored.runtime.name, mode)
            elif restored:
                restored.close()
            return dict(ok=True, startup_mode=mode)
        if path == '/api/login':
            if self.service.startup_mode == 'hybrid' and payload.get('environment', 'production') != 'production':
                raise ValueError('真實部位・模擬出場請登入正式證券帳號')
            if (isinstance(self.work, BrokerWorkspace) and self.has_custody() and session.intent
                    and session.status != 'login_failed'):
                raise ValueError('已有實單帳本正在恢復，請保留目前連線')
            result = await session.call('login', payload, limit=90)
            if not session.accounts and self.service.startup_mode == 'paper':
                try:
                    await self.handle('/api/quote-login', {})
                except ValueError:
                    pass  # Offline simulation remains available if data entitlement is unavailable.
            return result
        if path == '/api/quote-login':
            if self.service.startup_mode != 'paper':
                raise ValueError('無證券帳號不能下實單；請結束後選擇模擬模式')
            self.contracts = await session.call('quote_login')
            await self._activate_market_clock()
            await self._switch_live('paper')
            return dict(ok=True)
        if path == '/api/select-account':
            if payload.get('keys') is not None:
                raise ValueError('本版一次監控一個帳號；多帳號須使用隔離的券商連線')
            key = payload['key']
            if session.account_key and session.account_key != key:
                raise ValueError('切換證券帳號前請先登出。重新登入後會自動開啟所選帳號的帳本。')
            if session.status not in ('choose_account', 'connected'):
                raise ValueError('請先登入取得證券帳號清單')
            self.recovery_due = None
            if session.status != 'connected':
                self.contracts = await session.call('select', key)
            await self._activate_market_clock()
            self.service._set_stage('帳號已確認，正在開啟此帳號的帳本並接續監控')
            self._reset_monitoring()
            ready = await self._attach_monitoring()
            return dict(ok=True, monitoring_ready=ready, monitoring=self.monitoring())
        if path == '/api/watch':
            symbol = str(payload.get('symbol', '')).strip().upper()
            if symbol not in self.contracts:
                raise ValueError('查無支援的股票或新臺幣 ETF，請確認券商提供的商品與價格範圍')
            if symbol in session.watch:
                return dict(ok=True, symbol=symbol)
            await session.call('subscribe', [symbol])
            self._update_reference(adding_watch=True)
            self.work.desired_subscriptions.add(symbol)
            self.work.subscriptions.add(symbol)
            self.work._save()
            return dict(ok=True, symbol=symbol)
        if path == '/api/unwatch':
            symbol = str(payload.get('symbol', '')).strip().upper()
            for unit in self.work.state['units'].values():
                if unit['symbol'] != symbol:
                    continue
                active = any(o['unit'] == unit['ticket'] and not (o['terminal'] and o['filled'] == o['terminal_filled'])
                             for o in self.work.state['orders'].values())
                if unit['opened'] > unit['closed'] or active:
                    raise ValueError('這個股票仍有部位或未結委託，需保留行情供出場監控')
            await session.call('unsubscribe', symbol)
            self.work.desired_subscriptions.discard(symbol)
            self.work.subscriptions.discard(symbol)
            self.work.fresh_symbols.discard(symbol)
            self.books.pop(symbol, None)
            if self.service.startup_mode == 'paper':
                self.work.paper_depth.pop(symbol, None)
                self.work.paper_notices.pop(symbol, None)
            self.work.quotes.pop(symbol, None)
            self.quote_receipts.pop(symbol, None)
            self._update_reference()
            self.work._save()
            return dict(ok=True)
        if path == '/api/query-reports':
            await self._refresh_report_view()
            return dict(ok=True)
        if path == '/api/settings':
            if 'run_id' in payload and payload['run_id'] != self.work.run_id:
                raise ValueError('帳本已切換，請重新開啟交易參數')
            if not self._matches_account():
                raise ValueError('請先確認目前帳本的登入帳號')
            config = payload['config']
            schedule, _ = normalize_schedule(self.work.state['config'], config)
            if isinstance(self.work, SimulatedExitWorkspace):
                self.work._send('SIMULATION_SETTINGS', config=config | schedule)
                self.work._drain()
            else:
                await self._switch_live(self.service.startup_mode, config=config | schedule)
            return dict(ok=True)
        if path == '/api/mode':
            mode = payload.get('mode')
            if mode not in WORKSPACES and mode != 'offline':
                raise ValueError('未知交易模式')
            if mode not in (self.service.startup_mode, 'offline') or (mode == 'offline' and self.service.startup_mode != 'paper'):
                raise ValueError('本次啟動模式已固定；變更模式請結束後重新啟動')
            if mode == 'broker' and payload.get('confirmed') is not True:
                raise ValueError('請確認選定帳號與委託環境')
            if mode == 'broker' and payload.get('account_key') != session.account_key:
                raise ValueError('確認的帳號與目前連線不符')
            if mode == 'offline':
                if self.has_custody():
                    raise ValueError('目前帳本仍有未結部位或委託，請先完成處理')
                self._replace(Workspace(self.root, resume=True))
            else:
                await self._switch_live(mode)
            return dict(ok=True)
        if path == '/api/logout':
            if isinstance(self.work, BrokerWorkspace) and self.has_custody() and not payload.get('confirmed'):
                raise ValueError('仍有券商委託或部位；確認停止監控後才能登出')
            self.report_view = self.working_view = None
            self.report_error = ''
            self.report_dirty = False
            self.recovery_due = None
            if self.work.live:
                self._disconnect('已要求登出，停止行情與監控', retry=False)
            try:
                return await session.call('logout')
            finally:
                await self._stop_market_clock()

    def _disconnect(self, message, *, retry=True):
        session = self.session
        if self.clock_task is not None:
            self.clock_task.cancel()
        if retry and session.intent:
            self.monitor_failure_since = self.monitor_failure_since or time.monotonic()
        with session.lock:
            if session.status != 'unresponsive':
                session.status = 'disconnected'
            session.generation += 1
        self.report_dirty = bool(session.account_key)
        self.books.clear()
        self.bad_quotes.clear()
        self.quote_receipts.clear()
        if self._matches_account():
            self.work.online = False
            self.work.fresh_symbols.clear()
            self.work.subscriptions.clear()
            self.work._send('DISCONNECTED')
            self.work._drain()
            self.work.recovery.update(phase='reconnecting', message=message)
        if retry and session.intent:
            self.recovery_due = time.time() + retry_delay(self.attempt)
            self.attempt += 1
        else:
            self.recovery_due = None

    async def _refresh_report_view(self):
        session = self.session
        work = self.work
        owner = (session.account_key, session.generation)
        self.report_dirty = False
        self.report_at = time.monotonic()
        try:
            view = await session.call('query_reports')
        except Exception:
            if owner == (session.account_key, session.generation):
                self.report_dirty = True
                self.report_error = '券商回報更新失敗，保留最近一次讀取資料'
            raise
        if owner == (session.account_key, session.generation) and session.status == 'connected':
            snapshot = dict(view, generation=owner[1])
            self.report_view = display_reports(snapshot)
            if self.work is work and self._matches_account(work):
                work.record_review_view('report_review', snapshot)
            self.report_error = ''

    async def _reports(self):
        work, session = self.work, self.session
        if getattr(work, 'book_recovery', {}).get('pending'):
            self._pause_rebuilt()
            return
        generation = session.generation
        if isinstance(work, SimulatedExitWorkspace) and work.state['day'] != work.clock.date().isoformat():
            self._update_reference()
            self.needs_reconcile = True
        if work.state['day'] != work.clock.date().isoformat():
            self.monitor_step = 'reconcile'
            raise BoundaryError('原帳本仍有 ' + str(work.state['day']) + ' 的未結部位或委託，不能與 ' + work.clock.date().isoformat() + ' 的回報跨日匹配')
        self.monitor_step = 'subscriptions'
        await session.call('subscriptions')
        if not self._owns_live_feed(work, generation):
            return
        if isinstance(work, BrokerWorkspace):
            self.monitor_step = 'reports'
            reports = await session.call('reports')
            if not self._owns_live_feed(work, generation):
                return
            reports = work.prepare_reports(reports)
            self.monitor_step = 'inventory'
            try:
                inventory = await session.call('inventory')
            except BoundaryError:
                credit_activity = (any(credit_entry_condition(fill) for fill in reports['fills'])
                                   or any(is_credit(unit) for unit in work.state['units'].values()))
                if not credit_activity or session.status != 'connected':
                    raise
                inventory = None
            if self.work is not work or session.generation != generation:
                return
            day = work.clock.date().isoformat()
            now = time.monotonic()
            external_symbols = {f['symbol'] for f in reports['fills'] if f['symbol'] in self.contracts
                                and work.accepts_external_fill(f)}
            exit_symbols = external_symbols | {u['symbol'] for u in work.state['units'].values()
                                               if u['opened'] > u['closed']}
            if now - self.reference_at >= 5 and (self.reference_dirty or any(
                    not contract_for_day(work.contracts.get(symbol), day, exit_only=symbol in exit_symbols)
                    for symbol in work.desired_subscriptions | exit_symbols)):
                self.reference_at = now
                self.monitor_step = 'reference'
                updated = await session.call('contracts', sorted(exit_symbols))
                if self.work is not work or session.generation != generation:
                    return
                if updated != self.contracts:
                    self.contracts = updated
                    self._update_reference()
                self.reference_dirty = False
            # A settled fill in today's history must not undo a user's unwatch.
            state = work.state
            imported = state.get('external_imports', {})
            seen = set(state['seen_fills'])
            settled = {(row['broker_id'], e['id'], row['command']['symbol'])
                       for key, row in work.active_venue().items() if not row.get('external')
                       for e in row['executions'] if key + ':' + e['id'] in seen}
            new_symbols = {f['symbol'] for f in reports['fills'] if f['symbol'] in external_symbols
                           and f['broker_id'] + ':' + f['id'] not in imported
                           and (f['broker_id'], f['id'], f['symbol']) not in settled}
            missing = (new_symbols | work.required_symbols()) - self.session.watch
            if missing:
                self.monitor_step = 'subscriptions'
                await self.session.call('subscribe', sorted(missing))
                if self.work is not work or self.session.generation != generation:
                    return
                self._update_reference()
                work.desired_subscriptions.update(missing)
                work.subscriptions.update(missing)
            self.monitor_step = 'import_fills'
            issues = work.accept_reports(reports, inventory)
            if work.simulate_exits:
                work.inventory_confirmed_at = work.clock.isoformat()
            self.monitor_step = 'working_orders'
            working = await session.call('working_orders', reports)
            if self.work is not work or session.generation != generation:
                return
            self.working_view = self._working_snapshot(work, working)
            prices = {row['broker_id']: row['price'] for row in working['orders']
                      if row['day'] == working['day'] and not row['terminal'] and not row.get('issue') and row['price']}
            work.reports_working_prices = {
                key: row_price for key, row in work.active_venue().items()
                if key in work.reports_working and (row_price := prices.get(row['broker_id']))
            }
            work.record_review_view('working_review', self.working_view)
            observed = (reports, working['orders'])
            if observed != self.report_observed:
                self.report_observed = observed
                self.report_dirty = True
            self.monitor_step = 'reconcile'
            self._settle_controls()
            state = work.state
            expected = self._owned_inventory(state)
            credit_expected = self._owned_inventory(state, credit=True)
            holds = {**work.order_issues(), **issues, **working.get('symbol_issues', {})}
            for symbol, qty in credit_expected.items():
                if qty != work.venue_inventory.get(position_key(symbol, credit=True), 0):
                    holds.setdefault(symbol, '信用成交回報與帳本餘量待核對')
            mismatched = {symbol for symbol, qty in expected.items() if inventory is not None and symbol not in holds
                          and inventory.get(symbol, 0) - work.baseline.get(symbol, 0) != qty}
            for symbol in mismatched:
                holds[symbol] = '策略餘量與券商庫存待核對'
            venue = work.active_venue()
            owned_orders = {row['broker_id'] for row in venue.values()
                            if row['broker_id'] and not row.get('external')}
            if not work.simulate_exits:
                for credit, book in ((False, expected), (True, credit_expected)):
                    for symbol, qty in book.items():
                        if qty and opposite_in_flight(working['orders'], symbol, 'LONG' if qty > 0 else 'SHORT',
                                                         owned_orders, credit=credit):
                            holds.setdefault(symbol, '其他平台反向委託待確認')
            for key, row in venue.items():
                if key in work.reports_observed and not row['terminal'] and row['command']['symbol'] in mismatched:
                    work._cancel(key)
            # Entry eligibility belongs to entry checks. A stale watch-only
            # contract cannot block a completed close, or another live position.
            for symbol in {s for book in (expected, credit_expected) for s, qty in book.items() if qty}:
                if symbol not in holds and not contract_for_day(work.contracts.get(symbol), day, exit_only=True):
                    holds[symbol] = ('ETF 幣別或每張單位數待券商確認，暫停自動出場'
                                     if work.contracts.get(symbol, {}).get('etf_basis') == 'pending'
                                     else '等待可驗證的當日商品資料')
            if state['frozen'] or self.needs_reconcile or holds != state.get('symbol_holds', {}):
                work.reconcile(holds)
                self.needs_reconcile = work.state['frozen']
            if not work.state['frozen']:
                self.attempt = 0
                work.recovery.update(phase='checking_reports' if holds else 'idle',
                                     message='部分標的待核對' if holds else '原單、庫存與出場策略已恢復')
                for event in work.events:
                    command = event.get('command', {})
                    if command.get('reason') == 'CLOSE_REMAINDER':
                        unit = state['units'].get(command['unit'])
                        event['resolved'] = bool(unit and unit['opened'] == unit['closed'])
                    elif event['kind'] == 'ALERT' and not holds:
                        event['resolved'] = True
            return
        if self.needs_reconcile and self.work is work and session.generation == generation:
            self.work._send('HEALTH', api_ok=True, report_channel_ok=True, quote_channel_ok=True)
            self.work.reconcile()
            if not self.work.state['frozen']:
                self.needs_reconcile = False
                self.attempt = 0
                self.work.recovery.update(phase='idle', message='連線、原始行情訂閱與帳務已恢復')

    def _settle_controls(self):
        work, view = self.work, self.working_view
        session = self.session
        if (not isinstance(work, BrokerWorkspace) or not view or not self._owns_live_feed(work, view['generation'])
                or view['account_key'] != session.account_key or view['environment'] != session.environment):
            return
        by_id = {r['broker_id']: r for r in view['orders']}
        for key, control in list(work.state.get('order_controls', {}).items()):
            # Owned cancels settle in the position engine after the fill watermark.
            if control.get('manual_intervention'):
                continue
            if control['status'] not in OPEN_CONTROLS or control['day'] != view['day']:
                continue
            row = by_id.get(control['broker_id'])
            if not row or row['symbol'] != control['symbol'] or control['symbol'] in view.get('symbol_issues', {}):
                continue
            status = None
            if control['action'] == 'cancel' and row['terminal']:
                status = 'confirmed' if row['status'] in ('Cancelled', 'PartFilled_Cancelled') else 'ended_before_confirmation'
            elif control['action'] == 'reprice' and row['price_confirmed'] and row['price'] and Decimal(row['price']) == Decimal(control['price']):
                status = 'confirmed'
            elif row['terminal']:
                status = 'ended_before_confirmation'
            if status:
                work._send('ORDER_CONTROL_RESULT', control_id=key, status=status,
                           message='券商回報已確認' if status == 'confirmed' else '原單已了結，未確認本次改單結果')
        work._repair_control_prices()
        work._save()

    async def _cancel_external_entry_remainders(self):
        if self.session.read_only:
            return
        work, session = self.work, self.session
        if not isinstance(work, BrokerWorkspace) or not self.working_view:
            return
        needed = {}
        for unit in work.state['units'].values():
            if unit.get('dismissal'):
                continue
            intent = unit['intent']
            protective = (intent in ('STOP', 'EXTREME') or unit.get('external_closed', 0)
                          or intent == 'MANUAL' and not unit.get('control_hold_id'))
            if not protective and intent not in ('FORCE', 'CLOSING'):
                continue
            timing = None if protective else dict(
                reason='FORCE' if intent == 'FORCE' else 'CLOSING_HANDOFF',
                force=work.state['config']['force'])
            if (intent in ('STOP', 'EXTREME') and unit.get('exit_trigger')
                    and not unit.get('external_closed')):
                pending = work.state['orders'].get(unit.get('exit'))
                if (work.state['frozen'] or work.reports_generation != session.generation
                        or pending and pending.get('quote_revoked') and not pending.get('broker_id')):
                    continue
                timing = dict(reason='STOP_TRIGGER', trigger_at=unit['exit_trigger'].get('trade_at'))
            for source in unit.get('source_orders', [unit['source_order']] if unit.get('source_order') else []):
                # A separate protective cause remains valid without a schedule.
                if source not in needed or (protective and needed[source] is not None):
                    needed[source] = timing
        for row in self.working_view['orders']:
            if self.service.stop_requested.is_set():
                return
            if row['broker_id'] not in needed or not row['can_cancel']:
                continue
            timing = needed[row['broker_id']]
            if timing and (row['day'] != work.state['day'].replace('-', '')
                           or not session._cancel_in_window(session.market_now(), row['day'], timing)):
                continue
            base_id = 'auto-entry-cancel-' + self.working_view['day'] + '-' + row['broker_id']
            controls = work.state.get('order_controls', {})
            # Only a proven pre-dispatch time deferral permits another evaluation.
            control_id = base_id
            revision = 0
            while (control_id in controls and controls[control_id]['status'] == 'not_sent'
                   and controls[control_id].get('time_deferred')):
                revision += 1
                control_id = f'{base_id}-{revision}'
            if control_id in controls or any(
                    c.get('day') == row['day'] and c.get('broker_id') == row['broker_id']
                    and c.get('action') == 'cancel' and c['status'] in OPEN_CONTROLS for c in controls.values()):
                continue  # Crash or uncertain outcome never replays the cancellation effect.
            generation = session.generation
            payload = dict(action='cancel', broker_id=row['broker_id'], revision=row['revision'],
                           account_key=self.working_view['account_key'], generation=self.working_view['generation'])
            if timing:
                payload['timing'] = timing
            try:
                observed = await session.call('inspect_control', payload)
            except ControlNotSent:
                continue
            if self.service.stop_requested.is_set():
                return
            if self.work is not work or session.generation != generation:
                return
            work._send('ORDER_CONTROL_REQUEST', control_id=control_id,
                       request=dict(payload, logical_order=None, symbol=row['symbol'], day=observed['day'],
                                    reason='出場時撤銷外部原進場單餘量'))
            try:
                await session.call('control_order', payload)
                work._send('ORDER_CONTROL_RESULT', control_id=control_id, status='submitted', message='外部原進場單撤單已送出，等待確認')
            except TimedExitDeferred as error:
                work._send('ORDER_CONTROL_RESULT', control_id=control_id, status='not_sent',
                           time_deferred=True, message=str(error))
            except ControlNotSent:
                interrupted = bool(timing and timing['reason'] == 'STOP_TRIGGER'
                                   and (session.interrupted or generation != session.generation))
                work._send('ORDER_CONTROL_RESULT', control_id=control_id, status='not_sent',
                           time_deferred=interrupted, message='連線中斷，未送出撤單' if interrupted else '原單已變更，未送出撤單')
            except Exception:
                work._send('ORDER_CONTROL_RESULT', control_id=control_id, status='unknown', message='原進場單撤單結果未明，持續查詢')
            self.reports_at = 0

    @staticmethod
    def _wait_for_trigger(work, kind, key, row, at):
        # Only the SDK adapter can prove this leg did not reach the broker.
        # Keep the original job and price until the clock reaches its cited trade.
        row['trigger_not_before'] = at.isoformat()
        if kind == 'create':
            row['send_state'] = 'queued'
        work._save()
        work.mark_dispatch(kind, key, 'queued')
        work.jobs.append((kind, key))

    async def _job(self):
        work = self.work
        session = self.session
        if self.service.stop_requested.is_set():
            return
        if session.read_only or self.monitor_disabled or not self._owns_live_feed(work, session.generation):
            return
        connection = (session.generation, session.account_key)
        work.withdraw_stale_queued_orders()
        state = work.state

        def exit_first(job):
            _, (kind, key) = job
            return kind == 'create' and work.venue[key]['command']['purpose'] in ('ENTRY', 'TP')

        for i, (kind, key) in sorted(enumerate(work.jobs), key=exit_first):
            row = work.venue[key]
            pending = row.get('trigger_not_before')
            if pending and not row['terminal'] and session.market_now() < datetime.fromisoformat(pending):
                continue
            if kind == 'cancel':
                if row['terminal'] or (work.reports_generation == self.session.generation and key in work.reports_observed):
                    break
            elif work.reports_generation == self.session.generation and not action_blocked(state, row['command']['symbol']):
                break
        else:
            return
        work.jobs.pop(i)
        row = work.venue[key]
        row.pop('trigger_not_before', None)
        if kind == 'cancel':
            if row['terminal']:
                return
            cmd = row['command']
            order = state['orders'][key]
            unit = state['units'][cmd['unit']]
            reason = scheduled_cancel_reason(order, unit)
            if reason in ('NO_FILL_REPRICE', 'TIMED_REPRICE', 'CLOSING_HANDOFF', 'FORCE') and short_sale_wait(
                    state, unit, work.clock):
                work.mark_dispatch('cancel', key, 'retired')
                row['cancel_sent'] = False
                work._send('EXIT_CANCEL_RETAINED' if reason == 'NO_FILL_REPRICE' else 'TIMED_CANCEL_RETAINED',
                           order=key, same_price=None)
                work._save()
                return
            self.service._set_stage('正在提交撤單；等待券商終態確認')
            work.mark_dispatch('cancel', key, 'started')
            args = (row['broker_id'], connection)
            if reason in ('NO_FILL_REPRICE', 'TIMED_REPRICE', 'CLOSING_HANDOFF', 'ENTRY_CUTOFF', 'FORCE', 'STOP_TRIGGER'):
                config = state['config']
                timing = dict(reason=reason, force=config['force'], cutoff=entry_cutoff(config).isoformat())
                if reason in ('NO_FILL_REPRICE', 'TIMED_REPRICE'):
                    # Include a late partial fill learned after planning in the idle interval.
                    progress = [order.get(k) for k in ('reprice_progress_at', 'last_fill_at', 'ack_at', 'timed_reprice_at')]
                    timing.update(progress_at=max(filter(None, progress), default=order['since'],
                                                  key=datetime.fromisoformat),
                                  interval=exit_reprice_seconds(config))
                if reason == 'STOP_TRIGGER':
                    timing['trigger_at'] = unit['exit_trigger'].get('trade_at')
                if reason in ('FORCE', 'TIMED_REPRICE'):
                    timing.update(side=cmd['side'], max_age=config['stale_seconds'], low=unit['low'], high=unit['high'])
                if (reason in ('NO_FILL_REPRICE', 'TIMED_REPRICE', 'CLOSING_HANDOFF', 'FORCE')
                        and unit.get('exit_cond') == 'SHORT_DayTrade'):
                    timing.update(short_sale_exit=True, high=unit['high'], low=unit['low'],
                                  reference=state.get('contracts', {}).get(cmd['symbol'], {}).get('reference'),
                                  max_age=config['stale_seconds'])
                    restriction = short_sale_restriction(state, unit, work.clock)
                    if restriction:
                        timing.update(short_sale_reference=restriction['reference'],
                                      short_sale_strict=restriction['strict'],
                                      short_sale_trade_at=state['quotes'].get(cmd['symbol'], {}).get('at'))
                expected = dict(symbol=cmd['symbol'], side='B' if cmd['side'] == 'LONG' else 'S',
                                day=state['day'].replace('-', ''))
                if reason in ('TIMED_REPRICE', 'NO_FILL_REPRICE', 'FORCE'):
                    expected.update(filled=order['filled'], quantity=order['qty'])
                args += (expected, timing)
            try:
                result = await session.call('cancel', *args)
            except MarketExitDeferred as error:
                BrokerRuntime._wait_for_trigger(work, kind, key, row, error.not_before)
                return
            except ControlNotSent:
                if reason != 'STOP_TRIGGER' or self.work is not work:
                    return
                # The adapter proved no call occurred. Release this local pending
                # flag even if the generation changed during the final read.
                result = dict(ok=False, retained=True, same_price=None)
            except BoundaryError as error:
                if self.session.status != 'connected':
                    raise
                work._send('OPERATION_FAILED', symbol=row['command']['symbol'], message=str(error))
                self.reports_at = 0
                return
            if not result['ok']:
                if result.get('retained'):
                    work.clock = max(work.clock, self.session.market_now())
                    work.mark_dispatch('cancel', key, 'retired')
                    row['cancel_sent'] = False
                    work._send('EXIT_CANCEL_RETAINED' if reason == 'NO_FILL_REPRICE' else 'TIMED_CANCEL_RETAINED',
                               order=key, same_price=result['same_price'])
                    work._drain()
                elif result.get('recheck'):
                    work.mark_dispatch('cancel', key, 'queued')
                    work.reports_observed.discard(key)
                    work.jobs.append(('cancel', key))
                self.reports_at = 0
                return
            row['cancel_delivered'] = True
            work._save()
        else:
            self.service._set_stage('正在核對券商回報並提交委託')
            work.mark_dispatch('create', key, 'started')
            row['send_state'] = 'sending'
            row['sdk_condition'] = send_condition(row['command']['order_cond'])
            work._save()
            symbol = row['command']['symbol']
            credit = row['command']['order_cond'] in CREDIT_CONDITIONS
            expected = {position_key(symbol, credit=credit):
                        self._owned_inventory(state, credit=credit).get(symbol, 0)}
            owned_orders = {v['broker_id'] for v in work.venue.values()
                            if v['command']['symbol'] == symbol and not v.get('external') and v['broker_id']}
            command = dict(row['command'], trade_day=state['day'],
                           schedule={k: state['config'][k] for k in ('cool', 'force')})
            args = (command, work.baseline or {}, expected, connection, owned_orders)
            if credit:
                args += ({key: record for key, record in state.get('external_imports', {}).items()
                          if record['fill']['symbol'] == symbol},)
            try:
                result = await self.session.call('create', *args)
            except ShortSaleDeferred as error:
                work.clock = max(work.clock, self.session.market_now())
                work._send('SHORT_SALE_LIMIT', symbol=symbol, reference=error.reference, renew=True)
                work.withdraw_local(key, str(error))
                work._drain()
                return
            except TimedExitDeferred as error:
                work.clock = max(work.clock, self.session.market_now())
                work.withdraw_local(key, str(error))
                work._drain()
                return
            except MarketExitDeferred as error:
                if error.not_before is not None:
                    BrokerRuntime._wait_for_trigger(work, kind, key, row, error.not_before)
                    return
                work.withdraw_local(key, str(error), market_status=dict(phase=error.phase, at=error.at.isoformat()))
                work._drain()
                work._log('MARKET_EXIT_WAIT', str(error), order=key, symbol=symbol)
                return
            except ControlNotSent as error:
                # The adapter proved create_order was never invoked; this is not an unknown send.
                work._send('RECHECK_REQUIRED', symbol=symbol, reason=str(error))
                work.withdraw_local(key, str(error))
                work._log('RECHECK', str(error), order=key)
                self.needs_reconcile = True
                self.reference_at = 0
                self.reference_dirty = True
                return
            except BoundaryError as error:
                if self.session.status != 'connected':
                    raise
                work._send('OPERATION_FAILED', symbol=symbol, message=str(error))
                self.reports_at = 0
                return
            row['send_state'] = 'returned'
            if result.get('sequence'):
                row['sequence'] = result['sequence']
            if result.get('failure'):
                row['create_failure'] = result['failure']
            if result.get('conflicting_create'):
                row['conflicting_create'] = True
            if result['broker_id']:
                row['broker_id'] = result['broker_id']
                work._send('ACK', order=key, order_id=row['broker_id'])
            # Even a None return is queried, never resubmitted.
            work._save()
        self.reports_at = 0

    @staticmethod
    def _owned_inventory(state, *, credit=False):
        result = {}
        for unit in state['units'].values():
            if is_credit(unit) != credit:
                continue
            symbol = unit['symbol']
            result[symbol] = result.get(symbol, 0) + (unit['opened'] - unit['closed']) * (1 if unit['side'] == 'LONG' else -1)
        return result

    @staticmethod
    def _check_packet_clock(clock, event, receipt):
        """Observe timing without granting permission to use a quote or enter an order."""
        raw = event['raw']
        kind = raw.get('data_type')
        flags = quote_flags(raw)
        if (kind not in (1, 2) or not flags or not regular_match(flags)
                or kind == 2 and not match_volume(raw)):
            return
        received = datetime.fromisoformat(event['received_at'])
        at = raw_quote_time(raw, received)
        if at is None:
            return
        age = (received - at).total_seconds()
        key = 'depth_skew' if kind == 1 else 'trade_skew'
        receipt[key] = 0 if 0 <= age <= 6 else receipt.get(key, 0) + 1
        if receipt[key] == 2:
            clock.request_check()
        if receipt[key] >= 2:
            receipt['clock_warning_at'] = event['received_at']

    async def _accept_quote(self, event):
        work, session = self.work, self.session
        if (not self._owns_live_feed(work, event['generation'])
                or event['raw']['symbol'] not in session.watch):
            return
        work.recorder.emit('sdk_raw_quote', event)
        symbol = event['raw']['symbol']
        receipt = None
        if event['raw']['exchange'] in ('TWSE', 'OTC'):
            receipt = self.quote_receipts.get(symbol)
            if receipt is None or receipt['generation'] != event['generation']:
                receipt = self.quote_receipts[symbol] = dict(generation=event['generation'])
            receipt['last_packet_at'] = event['received_at']
            if session.market_clock is not None:
                self._check_packet_clock(session.market_clock, event, receipt)

        def note_timestamp_rejection(reason):
            receipt.update(last_reject_at=event['received_at'], rejection=reason,
                           consecutive_rejections=receipt.get('consecutive_rejections', 0) + 1)

        try:
            if self.service.startup_mode == 'paper' and not isinstance(work, BrokerWorkspace):
                if work.accept_paper_quote(event):
                    self.bad_quotes.discard(symbol)
                return
            row = raw_trade(event, self.books, on_timestamp_rejection=note_timestamp_rejection)
            if row and symbol in work.contracts:
                fields = {k: row[k] for k in ('bid', 'ask', 'bid_shares', 'ask_shares', 'trade_shares')}
                for key in ('depth_at', 'total_volume'):
                    if key in row:
                        fields[key] = row[key]
                if work._apply_quote(row, **fields):
                    self.bad_quotes.discard(symbol)
                    receipt['consecutive_rejections'] = 0
            elif symbol in work.contracts and event.get('exit_phase'):
                source_at, phase = event['exit_phase']
                work._send('EXIT_MARKET', symbol=symbol, source_at=source_at, market_phase=phase)
                work._drain()
        except (ArithmeticError, ValueError, TypeError) as error:
            if symbol not in self.bad_quotes:
                self.bad_quotes.add(symbol)
                work._log('QUOTE_NOTE', '略過不合法的行情 · ' + type(error).__name__, symbol=symbol)

    async def _feeds(self):
        lanes = SymbolPipelines(self._accept_quote)
        try:
            while not self.stopping:
                session, work = self.session, self.work
                if session.status != 'unresponsive':
                    self.service.progress_at = time.monotonic()
                if session.market_clock is not None and session.status in ('connected', 'quote_only'):
                    session.market_clock.check_resume()
                if work.live and self._owns_live_feed(work, session.generation):
                    work.clock = max(work.clock, session.market_now())
                for _ in range(256):
                    try:
                        event = session.events.get_nowait()
                    except Empty:
                        break
                    if (event['kind'] == 'disconnect' and event['generation'] == session.generation
                            and session.status in ('connected', 'quote_only')
                            and (event.get('channel') != 'quote' or session.watch)):
                        self._disconnect('券商連線中斷，將持續退避重試')
                    elif event['kind'] == 'quote':
                        try:
                            lanes.submit((event['raw']['symbol'], event['raw']['exchange']), event)
                        except asyncio.QueueFull:
                            session.note_gap(event['generation'])
                    elif event['kind'] == 'reports' and event['generation'] == session.generation:
                        if self._owns_live_feed(work, event['generation']):
                            work.recorder.emit('broker_order_event', event)
                        self.reports_at = 0
                        self.report_dirty = True
                await lanes.drain()
                now = time.monotonic()
                if (self._owns_live_feed(work, session.generation) and not self.monitor_disabled
                        and now - self.last_timer >= .5):
                    self.last_timer = now
                    work._timer()
                self.service.pipeline_stats.update({str(k): dict(queued=q.qsize(), processed=lanes.counts[k])
                                                   for k, q in lanes.queues.items()})
                if session.dropped != self.raw_drops:
                    self.raw_drops = session.dropped
                    self._disconnect('行情接收佇列有缺口，重新訂閱並等候新行情')
                self.service._publish_if_due()
                await asyncio.sleep(.025)
        except Exception as error:
            self._disconnect('行情資料待確認：' + type(error).__name__)
            if not self.stopping:
                self.feed_task = asyncio.create_task(self._feeds())
        finally:
            await lanes.close()

    async def _pump(self):
        try:
            while not self.stopping and not self.service.stop_requested.is_set():
                session, work = self.session, self.work
                now = time.monotonic()
                if not self.service.active_id and session.status in ('connected', 'quote_only'):
                    # A selected account with a failed book attachment must recover
                    # here too; requiring work.live was the silent offline fallback.
                    if ((session.account_key or session.quote_only) and not self.monitor_disabled
                            and (not self._owns_live_feed(work, session.generation) or self.monitor_failures)
                            and now >= self.monitor_retry_at):
                        await self._attach_monitoring()
                    work = self.work
                    generation = session.generation
                    if self._owns_live_feed(work, generation) and not self.monitor_disabled and not self.monitor_failures:
                        self._poll_short_lists(work, now)
                        await self._cancel_external_entry_remainders()
                        if self._owns_live_feed(work, generation) and isinstance(work, BrokerWorkspace) and work.jobs:
                            await self._job()
                        if self.service.stop_requested.is_set():
                            return
                        if self._owns_live_feed(work, generation) and now - self.reports_at >= 2:
                            self.reports_at = now
                            try:
                                await self._reports()
                                if self._owns_live_feed(work, generation) and not work.state['frozen']:
                                    self._reset_monitoring()
                            except Exception as error:
                                if self.work is work and session.generation == generation:
                                    self._monitoring_failure(error, '券商回報與庫存核對失敗')
                    # Read-only broker evidence remains available even when the
                    # strategy/book is disabled or has not attached successfully.
                    if self.report_dirty and session.status == 'connected' and now - self.report_at >= .5:
                        try:
                            await self._refresh_report_view()
                        except Exception:
                            if session.status == 'unresponsive':
                                raise
                if self.recovery_due and not self.monitor_disabled and time.time() >= self.recovery_due and not self.service.active_id:
                    self.recovery_due = None
                    if session.intent:
                        self.contracts = await session.call('recover', limit=90)
                        await self._activate_market_clock()
                        if (self.work is work and self._matches_account(work) and not self.service.active_id
                                and session.status in ('connected', 'quote_only')):
                            self._update_reference()
                            work.online = True
                            work.connection_generation = session.generation
                            work.subscriptions = set(session.watch)
                            work.fresh_symbols.clear()
                            self.needs_reconcile = True
                            self.reports_at = 0
                            self.report_dirty = bool(session.account_key)
                if (self.monitor_failure_since and not self.monitor_disabled
                        and time.monotonic()-self.monitor_failure_since >= MONITOR_RECOVERY_SECONDS):
                    self._monitoring_failure(BoundaryError('帳號層級核對未能在恢復期限內完成'), '出場監控恢復逾時', step='reconcile')
                self.service._publish_if_due()
                await asyncio.sleep(.04)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._monitoring_failure(error, '券商通道待恢復', step='connection')
            self._disconnect('原委託或行情資料待核對，將自動重試', retry=not self.monitor_disabled)
            if not self.stopping and self.session.status != 'unresponsive' and not self.monitor_disabled:
                self.task = asyncio.create_task(self._pump())

    def start(self):
        self.feed_task = asyncio.create_task(self._feeds())
        self.task = asyncio.create_task(self._pump())

    async def close(self):
        self.stopping = True
        self.recovery_due = None
        if self.short_task:
            self.short_task.cancel()
            await asyncio.gather(self.short_task, return_exceptions=True)
        if self.feed_task:
            self.feed_task.cancel()
            await asyncio.gather(self.feed_task, return_exceptions=True)
        if self.task:
            # The native order has its own lifetime. Keep awaiting its acknowledgement
            # so the ledger records it before closing, within the supervisor's deadline.
            await self.task
        try:
            if self.session.api is not None:
                await self.session.call('logout')
        finally:
            await self._stop_market_clock()
            self.session.close_executor()
