"""One engine owner with independently readable operation and shutdown state."""
from copy import deepcopy
from decimal import Decimal
import asyncio
import hashlib
import json
from pathlib import Path
from queue import Queue, Empty
import threading
import time
from uuid import uuid4

from .position_engine import initial, normalize_schedule
from .order_options import contract_for_day
from .prices import preview_price, targets
from .workspace import Workspace, csv_source
from .market import SymbolPipelines
from .recording import replay_source
from .reference_engine import protection
from .position_accounting import projected_cost
from .broker_runtime import ACCOUNT_MODES, WORKSPACES, BrokerRuntime, ROUTES as SDK_ROUTES


VIEW_REFRESH_SECONDS = .1


class RuntimeLock:
    def __init__(self, directory):
        self.path = Path(directory) / 'instance.lock'
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open('a+b')
        try:
            handle.seek(0)
            if not handle.read(1):
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if __import__('os').name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError('這個資料目錄已有工作台執行中') from None
        self.handle = handle

    def release(self):
        if self.handle:
            self.handle.close()
            self.handle = None


LABELS = {
    '/api/login': '登入券商並驗證連線',
    '/api/select-account': '確認證券帳號與行情訂閱',
    '/api/logout': '停止行情並登出券商',
    '/api/mode': '切換交易模式與獨立帳本',
    '/api/select-mode': '選定本次啟動模式',
    '/api/unwatch': '移除股票並取消行情訂閱',
    '/api/query-reports': '讀取券商委託與成交回報',
    '/api/working-orders': '讀取帳戶在途委託',
    '/api/order-control': '核對原單並提交撤單要求',
    '/api/quote-login': '啟用無證券帳號的行情模擬',
    '/api/watch': '訂閱股票原始行情',
    '/api/settings': '以新參數建立獨立交易帳本',
    '/api/schedule': '儲存目前帳本的進出場時間',
    '/api/exit-reprice': '儲存目前帳本的出場重掛秒數',
    '/api/open': '檢查商品、價格、數量與額度',
    '/api/paper-etf': '新增離線模擬 ETF',
    '/api/paper-position': '以指定成交價建立本機模擬部位',
    '/api/reconcile': '核對原委託、成交與策略庫存',
    '/api/book-recovery': '核對續抱與重建帳本資料',
    '/api/reconnect': '恢復連線並核對原委託',
    '/api/disconnect': '停止使用目前連線',
    '/api/cancel': '提交撤單並確認剩餘量',
    '/api/finish': '處理剩餘成交回報',
    '/api/manual-exit': '交由人工接手並核對平倉',
    '/api/control': '更新行情與監控狀態',
    '/api/quote': '接收行情並評估交易規則',
    '/api/raw-quote': '判別原始成交與行情來源',
    '/api/holdings': '設定未納入策略的既有庫存',
    '/api/fault': '更新測試情境',
    '/api/new': '建立新的測試帳本',
    '/api/import-csv': '讀取並驗證行情資料',
    '/api/import-recording': '讀取行情紀錄並建立回放帳本',
    '/api/export-recording': '保存完整行情與操作紀錄',
    '/api/export': '整理帳本、委託與事件紀錄',
    '/api/shutdown': '停止接收新操作',
}


class ApplicationService:
    def __init__(self, runtime, *, workspace_factory=Workspace, sdk_factory=None, resume_intent=None, startup_mode='paper'):
        self.runtime = Path(runtime).resolve()
        self.workspace_factory = workspace_factory
        self.instance_id = uuid4().hex
        self.condition = threading.Condition(threading.RLock())
        self.queue = Queue(maxsize=32)
        self.started = threading.Event()
        self.stop_requested = threading.Event()
        self.retry_close = threading.Event()
        self.cleanup_complete = threading.Event()
        self.broker_cleanup_confirmed = None
        self.phase = 'starting'
        self.stage = '載入帳本與交易狀態'
        self.state = None
        self._last_view_publish = float('-inf')
        self.operations = {}
        self.active_id = None
        self.shutdown_id = None
        self.shutdown_acknowledged = False
        self.closed_at = None
        self.workspace = None
        self.progress_at = time.monotonic()
        self.pipeline_stats = {}
        self.resume_intent = resume_intent
        if startup_mode is not None and startup_mode not in WORKSPACES:
            raise ValueError('未知啟動模式')
        self.startup_mode = startup_mode
        self.broker = BrokerRuntime(self, sdk_factory=sdk_factory)
        if startup_mode == 'hybrid':
            self.broker.session.read_only = True
        self.thread = threading.Thread(target=self._run, name='trading-engine-owner', daemon=False)

    def start(self, timeout=15):
        self.thread.start()
        if not self.started.wait(timeout):
            self.stop_requested.set()
            raise RuntimeError('工作台初始化尚未完成')
        if self.phase == 'failed':
            raise RuntimeError(self.stage)

    def _set_stage(self, message, *, publish=True):
        self.progress_at = time.monotonic()
        with self.condition:
            self.stage = message
            if self.active_id:
                operation = self.operations[self.active_id]
                operation['stage'] = message
                if not operation['steps'] or operation['steps'][-1]['message'] != message:
                    operation['steps'].append(dict(message=message, at=time.time()))
                    operation['steps'] = operation['steps'][-32:]
            self.condition.notify_all()
        if publish and self.workspace and not self.cleanup_complete.is_set():
            self._publish()

    def _activity(self, event):
        kind = event['kind']
        if kind == 'PROGRESS':
            self._set_stage(event['message'])
        elif kind in ('CREATE', 'CANCEL', 'FILL', 'RECONCILE', 'MANUAL_FILL'):
            cmd = event.get('command', {})
            purpose = {'ENTRY': '進場', 'TP': '停利', 'STOP_ROD': '停損限價 ROD', 'IOC': '停損 IOC',
                       'MARKET_ROD': '市價 ROD 出場', 'TIMED_ROD': '限定時間一檔出場',
                       'EXTREME': '停板限價出場'}.get(cmd.get('purpose'), '')
            self._set_stage(event['message'] + (' · ' + purpose if purpose else ''))

    def _publish(self):
        state = self.workspace.snapshot()
        if self.workspace.live:
            state['quote_feed'] = self.broker.quote_feed(state)
        with self.condition:
            self.state = state
            self._last_view_publish = time.monotonic()
            self.condition.notify_all()

    def _publish_if_due(self):
        # The idle, quote and report loops share one display cadence. Operations
        # publish directly when progress or a completed result must be visible.
        if time.monotonic() - self._last_view_publish >= VIEW_REFRESH_SECONDS:
            self._publish()

    def snapshot(self):
        with self.condition:
            result = deepcopy(self.state) if self.state else {}
            source = self.operations.get(self.active_id)
            active = deepcopy({k: v for k, v in source.items()
                               if k not in ('payload', 'fingerprint', 'result')}) if source else None
            result['backend'] = dict(instance_id=self.instance_id, phase=self.phase,
                                     stage=self.stage, actor_alive=self.thread.is_alive(),
                                     active_operation=active,
                                     shutdown_id=self.shutdown_id)
            result['backend']['symbol_pipelines'] = deepcopy(self.pipeline_stats)
            result['broker'] = self.broker.public()
            return result

    def operation(self, operation_id):
        self.finalize_shutdown()
        with self.condition:
            result = self.operations.get(operation_id)
            if result is None:
                return None
            public = {k: v for k, v in result.items() if k not in ('payload', 'fingerprint')}
            return deepcopy(public)

    def _new_operation(self, path, payload, operation_id):
        if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 80:
            raise ValueError('操作識別不合法，請重新整理後核對')
        fingerprint = hashlib.sha256(json.dumps([path, payload], sort_keys=True).encode()).hexdigest()
        existing = self.operations.get(operation_id)
        if existing:
            if existing['fingerprint'] != fingerprint:
                raise ValueError('相同操作識別不可更改內容')
            return existing, False
        if len(self.operations) >= 300:
            completed = [key for key, op in self.operations.items()
                         if op['status'] in ('succeeded', 'failed', 'cancelled') and key != self.shutdown_id]
            for key in completed[:100]:
                self.operations.pop(key)
            if len(self.operations) >= 300:
                raise ValueError('待處理操作已達上限，請先核對結果')
        op = dict(id=operation_id, instance_id=self.instance_id, path=path,
                  payload=deepcopy(payload), fingerprint=fingerprint,
                  status='queued', stage=LABELS.get(path, '等待處理'), steps=[],
                  created_at=time.time(), result=None, error=None)
        self.operations[operation_id] = op
        return op, True

    def submit(self, path, payload, operation_id):
        with self.condition:
            if self.startup_mode is None and path != '/api/select-mode':
                raise ValueError('請先選定本次啟動的模擬或實單模式')
            if path not in LABELS or path == '/api/shutdown':
                raise ValueError('未知操作')
            op, created = self._new_operation(path, payload, operation_id)
            if not created:
                return op['id']
            if self.phase != 'ready' or self.stop_requested.is_set():
                self.operations.pop(operation_id)
                raise ValueError('工作台正在結束，已停止接收新操作')
            try:
                self.queue.put_nowait(operation_id)
            except __import__('queue').Full:
                self.operations.pop(operation_id)
                raise ValueError('操作佇列已滿，請等待目前操作') from None
            self.condition.notify_all()
            return operation_id

    def request_shutdown(self, operation_id):
        with self.condition:
            if self.phase in ('closing', 'finalizing', 'closed') and self.shutdown_id:
                return self.shutdown_id
            op, _ = self._new_operation('/api/shutdown', {}, operation_id)
            self.shutdown_id = op['id']
            self.phase = 'closing'
            self.stage = '已收到結束要求，等待目前操作交回控制'
            self.stop_requested.set()
            self.retry_close.set()
            self.condition.notify_all()
            return op['id']

    def wait_result(self, operation_id, timeout=15):
        deadline = time.monotonic() + timeout
        with self.condition:
            while self.operations[operation_id]['status'] in ('queued', 'running'):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('操作仍在執行，請查詢原操作結果')
                self.condition.wait(remaining)
            return self.operation(operation_id)

    def preview(self, body):
        return preview_snapshot(self.snapshot(), body)

    def _execute(self, op):
        path, payload = op['path'], deepcopy(op['payload'])
        if path == '/api/paper-etf' and self.startup_mode != 'paper':
            raise ValueError('新增模擬 ETF 僅限本機演練')
        if path == '/api/paper-position':
            if self.startup_mode != 'paper' or getattr(self.workspace, 'broker_execution', False):
                raise ValueError('指定價建倉僅限本機模擬')
            if payload.get('run_id') != self.workspace.run_id:
                raise ValueError('模擬帳本已切換，請重新確認建倉資料')
        if path == '/api/open' and self.startup_mode == 'paper' and 'run_id' in payload:
            if payload['run_id'] != self.workspace.run_id:
                raise ValueError('模擬帳本已切換，請重新確認委託')
        if path in ('/api/schedule', '/api/exit-reprice'):
            work = self.workspace
            if payload.get('run_id') != work.run_id:
                raise ValueError('帳本已切換，請重新開啟交易參數')
            if self.startup_mode in ACCOUNT_MODES and not work.live:
                raise ValueError('請先登入並開啟選定帳號的帳本')
            session = self.broker.session
            if work.live and (session.account_key or session.quote_only) and not self.broker._matches_account():
                raise ValueError('正在切換帳本，請稍後重新開啟交易參數')
            if path == '/api/schedule':
                return work.update_schedule(payload.get('schedule'))
            return work.update_exit_reprice(payload.get('seconds'))
        if (self.startup_mode == 'broker' and self.broker.monitor_disabled
                and path not in ('/api/export', '/api/export-recording')):
            raise ValueError(self.broker.monitoring()['message'])
        if path == '/api/cancel' and self.startup_mode != 'paper':
            raise ValueError('券商模式只能使用已核對的在途原單撤單')
        if self.startup_mode == 'broker' and path == '/api/open' and not self.broker.monitoring()['active']:
            raise ValueError(self.broker.monitoring()['message'])
        if self.startup_mode in ACCOUNT_MODES and path in (
                '/api/new', '/api/import-csv', '/api/import-recording', '/api/play', '/api/step', '/api/seek'):
            raise ValueError('帳號監控模式不使用離線演練；請先完成帳號與監控恢復')
        if self.startup_mode == 'broker' and path == '/api/open' and self.workspace.snapshot()['mode'] != 'broker':
            raise ValueError('實單模式須先登入並選定證券帳號，不會改用本機撮合')
        if path in ('/api/new', '/api/import-csv', '/api/import-recording'):
            if 'run_id' in payload and payload['run_id'] != self.workspace.run_id:
                raise ValueError('帳本已切換，請重新開啟交易參數')
            if self.workspace.live:
                raise ValueError('請先切回離線帳本，再使用回放與建立帳本工具')
            config = payload.get('config') or None
            source = csv_source(payload['csv']) if path == '/api/import-csv' else None
            reference_data = None
            if path == '/api/import-recording':
                source = replay_source(payload['text'])
                header = json.loads(next(line for line in payload['text'].splitlines() if line.strip()))['payload']
                config = config or header['config']
                reference_data = deepcopy(header['contracts'])
                for row in source:
                    reference_data.setdefault(row['symbol'], row['reference'])
            elif config:
                schedule, _ = normalize_schedule(initial()['config'], config)
                config = config | schedule
            initial(config)
            old = self.workspace
            replacement = self.workspace_factory(self.runtime, new=True, config=config, source=source,
                                                 reference_data=reference_data)
            if path == '/api/import-recording':
                replacement.source_kind = '已錄製成交行情回放'
            old.on_activity = None
            old.close()
            self.workspace = replacement
            replacement.on_activity = self._activity
            replacement.should_stop = self.stop_requested.is_set
            return dict(ok=True)
        if path == '/api/export-recording':
            return self.workspace.rotate_recording()
        if path == '/api/export':
            return self.workspace.export()
        return self.workspace.action(path, payload)

    def _finish(self, op, status, *, result=None, error=None):
        with self.condition:
            op.update(status=status, result=result, error=error, finished_at=time.time())
            self.condition.notify_all()

    def _close_workspace(self):
        self.active_id = self.shutdown_id
        op = self.operations[self.shutdown_id]
        op['status'] = 'running'
        try:
            self._set_stage('停止接收新操作')
            while True:
                try:
                    pending = self.queue.get_nowait()
                except Empty:
                    break
                self._finish(self.operations[pending], 'cancelled', error='結束程式已取消尚未開始的操作')
            self.workspace.playing = False
            self._set_stage('停止行情推進與策略評估')
            if self.broker_cleanup_confirmed is False:
                self.workspace._log('BROKER_CLOSE_UNCONFIRMED', '券商登出未確認；繼續保存帳本並結束')
            self.workspace._log('WORKSPACE_STOP', '工作台停止，未完成部位與委託保留')
            self._publish()
            self.workspace.close()
            with self.condition:
                self.state['recording'] = self.workspace.recorder.status()
            self.cleanup_complete.set()
            with self.condition:
                self.phase = 'finalizing'
                self.stage = '帳本與資料庫已關閉，等待背景執行緒結束'
                op['stage'] = self.stage
                self.condition.notify_all()
            return True
        except Exception as error:
            with self.condition:
                self.phase = 'close_failed'
                self.stage = '尚未確認資源已關閉，請保留工作台核對'
                self._finish(op, 'failed', error=str(error))
            return False

    def _run(self):
        asyncio.run(self._run_async())

    async def _run_async(self):
        pipelines = SymbolPipelines(self._dispatch_market)
        try:
            self.workspace = self.broker.restore_book() or self.workspace_factory(self.runtime)
            self.broker._bind(self.workspace)
            self._publish()
            with self.condition:
                self.phase = 'ready'
                self.stage = '工作台已就緒'
            self.started.set()
            self.broker.start()
            if self.resume_intent:
                intent, self.resume_intent = self.resume_intent, None
                self.broker.session.desired_account_key = intent['account_key']
                restore = [('/api/login', intent['login'])]
                if intent.get('account_key'):
                    restore.append(('/api/select-account', {'key': intent['account_key']}))
                for path, payload in restore:
                    op, _ = self._new_operation(path, payload, uuid4().hex)
                    await self._perform(op)
                    if op['status'] != 'succeeded':
                        self.broker._disconnect('引擎已恢復，正在自動重建券商連線')
                        break
                intent.clear()
            while True:
                if self.stop_requested.is_set():
                    await pipelines.drain()
                    self.retry_close.clear()
                    if self.broker_cleanup_confirmed is None:
                        try:
                            self._set_stage('停止即時行情並登出券商')
                            await self.broker.close()
                            self.broker_cleanup_confirmed = True
                        except Exception:
                            self.broker_cleanup_confirmed = False
                    if self._close_workspace():
                        await pipelines.close()
                        return
                    while not self.retry_close.is_set():
                        await asyncio.sleep(.05)
                    continue
                try:
                    operation_id = self.queue.get_nowait()
                except Empty:
                    with self.condition:
                        if self.stop_requested.is_set():
                            continue
                    await self._tick_market(pipelines)
                    self._publish_if_due()
                    if self.broker.session.status != 'unresponsive':
                        self.progress_at = time.monotonic()
                    await asyncio.sleep(.025)
                    continue
                op = self.operations[operation_id]
                if op['path'] in ('/api/quote', '/api/raw-quote'):
                    try:
                        pipelines.submit((op['payload'].get('symbol'), op['payload'].get('mode', 'COMMON')), op)
                    except asyncio.QueueFull:
                        self._finish(op, 'failed', error='此商品行情佇列已滿，紀錄缺口並暫停來源')
                    await asyncio.sleep(0)
                else:
                    # Cross-symbol ledger effects and controls form an explicit ordering barrier.
                    await pipelines.drain()
                    await self._perform(op)
                self.pipeline_stats = {str(key): dict(queued=q.qsize(), processed=pipelines.counts[key])
                                       for key, q in pipelines.queues.items()}
        except Exception as error:
            if self.workspace:
                try:
                    self.workspace.on_activity = None
                    self.workspace.close()
                    self.cleanup_complete.set()
                except Exception:
                    pass
            else:
                self.cleanup_complete.set()
            with self.condition:
                self.phase = 'failed'
                self.stage = '引擎啟動或執行失敗：' + type(error).__name__
                self.condition.notify_all()
            self.started.set()
        finally:
            if self.broker.task:
                self.broker.task.cancel()
            if self.broker.feed_task:
                self.broker.feed_task.cancel()
            self.broker.session.close_executor()
            for task in pipelines.tasks.values():
                task.cancel()
            await asyncio.gather(*pipelines.tasks.values(), return_exceptions=True)

    async def _dispatch_market(self, item):
        if 'frame_row' not in item:
            await self._perform(item)
            return
        row = item['frame_row']
        fields = {k: row[k] for k in ('bid', 'ask', 'bid_shares', 'ask_shares', 'trade_shares') if k in row}
        self.workspace._apply_quote(row, **fields)
        self.progress_at = time.monotonic()

    async def _tick_market(self, pipelines):
        work = self.workspace
        if work.live or self.startup_mode in ACCOUNT_MODES:
            return
        work._recover_tick()
        wall = time.monotonic()
        elapsed, work._wall = wall - work._wall, wall
        if not work.playing:
            work._advance = 0
            return
        work._advance += elapsed * work.speed
        for _ in range(30):
            if work.cursor >= len(work.source):
                work.playing = False
                break
            from datetime import datetime
            at = work.source[work.cursor]['at']
            delta = max(0, (datetime.fromisoformat(at) - work.clock).total_seconds())
            if work._advance < delta:
                break
            work._advance -= delta
            while work.cursor < len(work.source) and work.source[work.cursor]['at'] == at:
                row = work.source[work.cursor]
                await pipelines.enqueue((row['symbol'], row.get('mode', 'COMMON')), dict(frame_row=row))
                work.cursor += 1
            await pipelines.drain()
            work._timer()
            work._save()
            if self.stop_requested.is_set():
                break

    async def _perform(self, op):
        with self.condition:
            if self.stop_requested.is_set():
                self._finish(op, 'cancelled', error='結束程式已取消尚未開始的操作')
                return
            self.active_id = op['id']
            op['status'] = 'running'
        self._set_stage(LABELS[op['path']])
        outcome, result, failure = 'failed', None, None
        try:
            if self.broker.session.read_only and op['path'] in (
                    '/api/open', '/api/paper-position', '/api/paper-etf', '/api/cancel', '/api/order-control', '/api/manual-exit'):
                self.broker.session._assert_writable()
            # SQLite and the reducer have one owner. No await may split a quantity reservation.
            broker_action = op['path'] in SDK_ROUTES or (
                op['path'] == '/api/reconcile' and
                (self.startup_mode in ACCOUNT_MODES or getattr(self.workspace, 'broker_execution', False)))
            result = await self.broker.handle(op['path'], op['payload']) if broker_action else self._execute(op)
            if self.stop_requested.is_set():
                outcome, failure = 'cancelled', '已停止後續工作，請依保存的帳本核對結果'
            else:
                self._set_stage('操作完成，狀態已更新')
                outcome = 'succeeded'
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            failure = ('原帳本的出場設定不同，已保留原設定；請重新確認帳號與帳務。'
                       if str(error) == '既有交易日不得無聲修改參數' else str(error))
        except Exception as error:
            self.workspace.playing = False
            self.workspace._log('ALERT', '操作中斷，已暫停；請查核原操作及帳本', error_type=type(error).__name__)
            failure = '操作中斷：' + type(error).__name__ + '；請核對原結果，不要重送交易'
        finally:
            if op['path'] == '/api/login':
                op['payload'].clear()
            self._publish()
            self.progress_at = time.monotonic()
            with self.condition:
                self.active_id = None
                if not self.stop_requested.is_set():
                    self.stage = '工作台已就緒'
                # Publish the changed ledger before readers observe a terminal operation.
                self._finish(op, outcome, result=result if outcome == 'succeeded' else None, error=failure)

    def finalize_shutdown(self):
        with self.condition:
            if self.phase == 'finalizing' and self.cleanup_complete.is_set() and not self.thread.is_alive():
                self.phase = 'closed'
                self.stage = '背景引擎已結束，帳本已保存'
                self.closed_at = time.monotonic()
                self._finish(self.operations[self.shutdown_id], 'succeeded',
                             result=dict(engine_closed=True, saved=True, instance_id=self.instance_id,
                                         broker_cleanup_confirmed=self.broker_cleanup_confirmed is True,
                                         recording_complete=self.state.get('recording', {}).get('complete', False)))

    def close(self, timeout=15):
        if self.thread.is_alive():
            self.request_shutdown(uuid4().hex)
            self.thread.join(timeout)
        if self.thread.is_alive():
            raise RuntimeError('引擎尚未結束；保留程序與資料鎖，不宣稱已關閉')
        self.finalize_shutdown()

    def should_exit_http(self):
        self.finalize_shutdown()
        if self.phase != 'closed':
            return False
        elapsed = time.monotonic() - self.closed_at
        # Let already-open pages observe the same final receipt before HTTP exits.
        return elapsed >= (2 if self.shutdown_acknowledged else 8)


def preview_snapshot(state, body):
    side, symbol = body['side'], body['symbol']
    if side not in ('LONG', 'SHORT') or symbol not in state.get('contracts', {}):
        raise ValueError('商品或方向不支援')
    contract = state['contracts'][symbol]
    price = preview_price(body['price'], symbol)
    lots = body.get('lots', 1)
    if type(lots) is not int or lots <= 0:
        raise ValueError('張數須為正整數')
    estimate, shares, scale_in = projected_cost(state['units'], symbol, side, lots * 1000, price,
                                               credit=body.get('daytrade_type') == 'credit')
    day = state['clock'][:10]
    tp, sl = targets(estimate, side, state['config'], Decimal(contract['low']), Decimal(contract['high']), day, symbol=symbol)
    available = (state.get('broker', {}).get('quote_source') != 'live'
                 or contract_for_day(contract, day, exit_only=True))
    rule = protection(dict(opened=1000, notional=str(estimate * 1000), side=side, symbol=symbol,
                           low=contract['low'], high=contract['high']), state['config'], day,
                      available=available)
    return dict(tp=str(tp), sl=str(sl), low=contract['low'], high=contract['high'], protection=rule,
                average=str(estimate), shares=shares, scale_in=scale_in)
