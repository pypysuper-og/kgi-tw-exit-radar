"""HTTP-side supervisor. Each engine generation has fresh IPC and exclusive ledger ownership."""
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
from queue import Empty, Full
import threading
import time
from uuid import uuid4

from .market import retry_delay
from .position_accounting import active_order
from .service import ApplicationService, preview_snapshot
from .workspace import Workspace


RESTART_CAUSES = {
    'engine_exited': '交易引擎已退出，正在重新啟動',
    'startup_timeout': '交易引擎啟動逾時，正在重新啟動',
    'progress_timeout': '交易引擎未回報進度，正在重新啟動',
}


def engine_child(runtime, generation, incoming, outgoing, parent_timeout, resume_intent=None, startup_mode=None):
    service = ApplicationService(runtime, workspace_factory=partial(Workspace, resume=True), resume_intent=resume_intent, startup_mode=startup_mode)
    last_parent = time.monotonic()
    normal = False
    emitted = {}
    try:
        service.start()
        while True:
            try:
                message = incoming.get(timeout=.1)
            except Empty:
                message = None
            if message and message['generation'] == generation:
                last_parent = time.monotonic()
                kind = message['kind']
                if kind != 'heartbeat':
                    try:
                        if kind == 'submit':
                            result = service.submit(message['path'], message['payload'], message['id'])
                        elif kind == 'shutdown':
                            result = service.request_shutdown(message['id'])
                        else:
                            raise ValueError('未知引擎要求')
                        reply = dict(kind='reply', id=message['id'], ok=True, result=result)
                    except Exception as error:
                        reply = dict(kind='reply', id=message['id'], ok=False, error=str(error))
                    outgoing.put(reply | dict(generation=generation), timeout=1)
            if time.monotonic() - last_parent > parent_timeout:
                service.request_shutdown(uuid4().hex)
            service.finalize_shutdown()
            with service.condition:
                changes, versions = {}, {}
                for key, operation in service.operations.items():
                    version = (operation['status'], operation['stage'], operation.get('finished_at'))
                    if emitted.get(key) != version:
                        changes[key] = deepcopy({k: v for k, v in operation.items() if k != 'payload'})
                        versions[key] = version
                packet = dict(kind='state', generation=generation, snapshot=service.snapshot(),
                              operations=changes, progress_at=service.progress_at,
                              phase=service.phase, stage=service.stage,
                              shutdown_id=service.shutdown_id)
            try:
                outgoing.put_nowait(packet)
                emitted.update(versions)
            except Full:
                pass
            if service.phase == 'closed':
                normal = True
                break
            if service.phase == 'failed':
                break
    finally:
        service.close()
        if normal:
            try:
                outgoing.put(dict(kind='normal_exit', generation=generation), timeout=1)
            except Full:
                pass
        if time.monotonic() - last_parent > parent_timeout:
            # A missing parent cannot drain the reply pipe. Do not wait forever for its feeder.
            outgoing.cancel_join_thread()
        outgoing.close()
        incoming.close()


class EngineSupervisor:
    def __init__(self, runtime, *, heartbeat_timeout=15, startup_timeout=20, startup_mode=None,
                 shutdown_timeout=15):
        self.runtime = Path(runtime).resolve()
        self.instance_id = uuid4().hex
        self.phase, self.stage = 'starting', '啟動獨立交易引擎'
        self.heartbeat_timeout, self.startup_timeout = heartbeat_timeout, startup_timeout
        self.condition = threading.Condition(threading.RLock())
        self.started = threading.Event()
        self.finished = threading.Event()
        self.shutdown_acknowledged = False
        self.shutdown_id = None
        self.shutdown_timeout = shutdown_timeout
        self.shutdown_deadline = None
        self.shutdown_child_result = None
        self.previous_shutdown = self._read_previous_shutdown()
        self.closed_at = None
        self.stop_intent = False
        self.generation = 0
        self.restarts = 0
        self.operations = {}
        self.state = {}
        self.pending = {}
        self.process = None
        self.incoming = self.outgoing = None
        self._session_intent = None
        self._pending_logins = {}
        self._authenticated_login = None
        self.startup_mode = startup_mode
        self.thread = threading.Thread(target=self._monitor, name='engine-supervisor', daemon=False)

    def start(self, timeout=25):
        self.thread.start()
        if not self.started.wait(timeout):
            self.stop_intent = True
            raise RuntimeError('引擎尚未完成啟動，請查閱啟動記錄')
        if self.phase == 'failed':
            raise RuntimeError(self.stage)

    def _spawn(self):
        context = mp.get_context('spawn')
        self.generation += 1
        self.incoming, self.outgoing = context.Queue(64), context.Queue(64)
        self.process = context.Process(target=engine_child, name='trading-engine',
                                       args=(str(self.runtime), self.generation, self.incoming,
                                             self.outgoing, self.heartbeat_timeout * 2, self._session_intent, self.startup_mode))
        self.process.start()
        self.spawned_at = time.monotonic()
        self.last_progress = self.spawned_at
        self.generation_ready = False
        self.next_heartbeat = 0

    def _retire(self):
        # The Process object retains the exact native process handle; never kill by a discovered PID.
        process = self.process
        if process:
            if process.is_alive():
                process.terminate()
                process.join(3)
            if process.is_alive():
                process.kill()
                process.join(3)
            if process.is_alive():
                raise RuntimeError('原引擎尚未退出，禁止啟動另一個帳本 owner')
            process.join()
        for queue in (self.incoming, self.outgoing):
            if queue:
                queue.cancel_join_thread()
                queue.close()
        self.incoming = self.outgoing = None

    def _failed_generation(self, cause):
        with self.condition:
            broker = self.state.get('broker') or {}
            operation = (self.state.get('backend') or {}).get('active_operation') or {}
            restart = dict(at=datetime.now(timezone.utc).isoformat(), cause=cause,
                           engine_generation=self.generation, exit_code=self.process.exitcode,
                           last_progress_age_ms=round((time.monotonic() - self.last_progress) * 1000),
                           operation=operation.get('path'), broker_status=broker.get('status'),
                           broker_stage=(broker.get('progress') or {}).get('stage'))
            self.stage = RESTART_CAUSES[cause] + '；保留帳本與原操作，不重送'
            self.phase = 'restarting'
            self.state.update(frozen=True, online=False)
            for quote in self.state.get('quotes', []):
                quote['fresh'] = False
            self.state['recovery'] = dict(phase='restarting', message='原引擎退出後，正在載入帳本與恢復連線')
            for key, operation in self.operations.items():
                if operation['status'] in ('queued', 'running'):
                    operation.update(status='failed', error='引擎中斷，結果未明；請核對原帳本，沒有重新送出', finished_at=time.time())
            for item in self.pending.values():
                item.update(done=True, error='引擎已更換，原要求結果需核對')
            self._pending_logins.clear()
            self._authenticated_login = None
            self.condition.notify_all()
        self._retire()
        self.restarts += 1
        path = self.runtime / 'diagnostics' / f'restart-{time.time_ns():020d}-{self.instance_id}.json'
        self._write_diagnostic_receipt(path, restart)

    def _accept(self, packet):
        if packet.get('generation') != self.generation:
            return
        with self.condition:
            if packet['kind'] == 'reply':
                pending = self.pending.get(packet['id'])
                if pending is not None:
                    pending.update(done=True, error=packet.get('error'))
            elif packet['kind'] == 'state':
                self.last_progress = packet['progress_at']
                self.state = packet['snapshot']
                account_confirmed = False
                for key, source in packet['operations'].items():
                    source['instance_id'] = self.instance_id
                    if key == self.shutdown_id and source['path'] == '/api/shutdown':
                        if source['status'] == 'succeeded':
                            self.shutdown_child_result = source['result']
                        # Only the supervisor can confirm the owned process exited.
                        source.update(status='running', result=None, error=None, finished_at=None)
                    elif source.get('result') and isinstance(source['result'], dict) and 'instance_id' in source['result']:
                        source['result']['instance_id'] = self.instance_id
                    self.operations[key] = source
                    if source['status'] in ('queued', 'running') or self.stop_intent:
                        continue
                    if source['path'] == '/api/login':
                        login = self._pending_logins.pop(key, None)
                        if login is not None and source['status'] == 'succeeded':
                            self._authenticated_login = login
                            account_confirmed = True  # A quote-only login can complete in one operation.
                    elif source['path'] in ('/api/select-account', '/api/quote-login'):
                        account_confirmed |= source['status'] == 'succeeded'
                if not self.stop_intent or packet['phase'] in ('closing', 'finalizing', 'closed', 'close_failed'):
                    self.phase, self.stage = packet['phase'], packet['stage']
                broker = self.state.get('broker', {})
                if (account_confirmed and self._authenticated_login is not None
                        and broker.get('status') in ('connected', 'quote_only')):
                    self._session_intent = dict(login=self._authenticated_login, account_key=broker['account_key'])
                    self._authenticated_login = None
                if packet['shutdown_id']:
                    self.shutdown_id = packet['shutdown_id']
                if self.phase == 'ready':
                    self.generation_ready = True
                    self.started.set()
            elif packet['kind'] == 'normal_exit':
                self.stop_intent = True
            self.condition.notify_all()

    def _monitor(self):
        try:
            self._spawn()
            while True:
                while True:
                    try:
                        self._accept(self.outgoing.get_nowait())
                    except Empty:
                        break
                now = time.monotonic()
                alive = self.process.is_alive()
                if self.phase == 'closed':
                    self.stop_intent = True
                    self.process.join(3)
                    self._finish_shutdown(forced=self.process.is_alive(), reason='engine_exit_timeout')
                    break
                if self.shutdown_deadline is not None:
                    if not alive or self.phase == 'close_failed' or now >= self.shutdown_deadline:
                        reason = 'engine_lost' if not alive else (
                            'ledger_cleanup_failed' if self.phase == 'close_failed' else 'shutdown_timeout')
                        self._finish_shutdown(forced=True, reason=reason)
                        break
                elif not alive or self._progress_expired(now):
                    if self.stop_intent:
                        break
                    if not alive:
                        cause = 'engine_exited'
                    elif self.generation_ready:
                        cause = 'progress_timeout'
                    else:
                        cause = 'startup_timeout'
                    self._failed_generation(cause)
                    delay = retry_delay(min(self.restarts - 1, 9))
                    if self.finished.wait(delay):
                        break
                    with self.condition:
                        if self.stop_intent:
                            break
                        self._spawn()
                    continue
                if now >= self.next_heartbeat:
                    try:
                        self.incoming.put_nowait(dict(kind='heartbeat', generation=self.generation))
                    except Full:
                        pass
                    self.next_heartbeat = now + .5
                self.finished.wait(.025)
        except Exception as error:
            self.phase, self.stage = 'failed', type(error).__name__ + ': ' + str(error)
            self.started.set()
        finally:
            try:
                if self.shutdown_deadline is not None and self.closed_at is None:
                    self._finish_shutdown(forced=True, reason='supervisor_interrupted')
                else:
                    self._retire()
            finally:
                self.finished.set()
                with self.condition:
                    self.condition.notify_all()

    def _read_previous_shutdown(self):
        try:
            path = max((self.runtime / 'diagnostics').glob('shutdown-*.json'), default=None)
            if path is not None:
                receipt = json.loads(path.read_text(encoding='utf-8'))
                if receipt.get('reason') != 'clean':
                    return dict(at=receipt.get('at'), saved=receipt.get('saved'),
                                broker_cleanup_confirmed=receipt.get('broker_cleanup_confirmed'),
                                file='diagnostics/' + path.name)
        except (OSError, ValueError, AttributeError):
            pass
        return None

    @staticmethod
    def _write_diagnostic_receipt(path, receipt):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stage = path.with_suffix('.tmp')
            with stage.open('w', encoding='utf-8') as stream:
                json.dump(receipt, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            stage.replace(path)
        except OSError:
            return False
        return True

    def _finish_shutdown(self, *, forced, reason):
        with self.condition:
            if self.closed_at is not None:
                return
            verified = self.shutdown_child_result or {}
            active = (self.state.get('backend') or {}).get('active_operation') or {}
            result = dict(saved=verified.get('saved') is True,
                          broker_cleanup_confirmed=verified.get('broker_cleanup_confirmed') is True,
                          recording_complete=verified.get('recording_complete') is True,
                          forced=forced)
            if not forced:
                reason = 'clean' if result['broker_cleanup_confirmed'] else 'broker_cleanup_unconfirmed'
            self.phase, self.stage = 'finalizing', '正在確認本機引擎已結束'
            snapshot = dict(available=bool(self.state),
                            active_operation_id=active.get('id') if active.get('path') != '/api/shutdown' else None,
                            open_positions=sum(bool(row.get('position')) for row in self.state.get('units', [])),
                            active_orders=sum(active_order(row) for row in self.state.get('orders', [])))
        path = self.runtime / 'diagnostics' / f'shutdown-{time.time_ns():020d}-{self.instance_id}.json'
        receipt = dict(at=datetime.now(timezone.utc).isoformat(), instance_id=self.instance_id,
                       reason=reason, engine_stopped=False, snapshot=snapshot, mode=self.startup_mode, **result)
        # Preserve the last known state before using the exact owned child handle.
        recorded = forced and self._write_diagnostic_receipt(path, receipt)
        self._retire()
        receipt['engine_stopped'] = True
        recorded = self._write_diagnostic_receipt(path, receipt) or recorded
        with self.condition:
            self.phase = 'closed'
            self.stage = '背景引擎已結束，帳本已保存' if reason == 'clean' else '本機引擎已停止，請核對原帳本'
            self.closed_at = time.monotonic()
            operation = self.operations.get(self.shutdown_id)
            if operation:
                operation.update(status='succeeded', stage=self.stage, error=None, finished_at=time.time(),
                                 result=dict(engine_closed=True, instance_id=self.instance_id,
                                             recovery_file=('diagnostics/' + path.name) if recorded else None,
                                             **result))
            self.condition.notify_all()

    def _progress_expired(self, now):
        if not self.generation_ready:
            return now - self.spawned_at > self.startup_timeout
        return now - self.last_progress > self.heartbeat_timeout

    def _request(self, operation_id, **fields):
        with self.condition:
            if self.stop_intent:
                raise ValueError('工作台正在結束，已停止接收新操作')
            if not self.process or not self.process.is_alive() or self.incoming is None:
                raise ValueError('引擎正在恢復，請等候原帳本狀態')
            key = operation_id
            packet = dict(kind='submit', generation=self.generation, id=key, **deepcopy(fields))
            pending = self.pending[key] = dict(done=False, error=None)
            try:
                self.incoming.put_nowait(packet)
            except Full:
                self.pending.pop(key, None)
                raise ValueError('引擎要求佇列已滿') from None
            deadline = time.monotonic() + 3
            while not pending['done'] and not self.finished.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('引擎尚未確認接收；請查原操作，不要重新送出')
                self.condition.wait(remaining)
            self.pending.pop(key, None)
            if pending['error']:
                raise ValueError(pending['error'])
            return key

    def snapshot(self):
        with self.condition:
            result = deepcopy(self.state)
            backend = result.setdefault('backend', {})
            backend.update(instance_id=self.instance_id, phase=self.phase, stage=self.stage,
                           shutdown_id=self.shutdown_id, engine_generation=self.generation,
                           engine_pid=self.process.pid if self.process else None,
                           engine_restarts=self.restarts,
                           actor_alive=bool(self.process and self.process.is_alive()),
                           previous_shutdown=self.previous_shutdown)
            return result

    def submit(self, path, payload, operation_id):
        fingerprint = hashlib.sha256(json.dumps([path, payload], sort_keys=True).encode()).hexdigest()
        with self.condition:
            if self.stop_intent:
                raise ValueError('工作台正在結束，已停止接收新操作')
            if self.phase != 'ready':
                raise ValueError('引擎正在恢復，請等待帳本核對')
            known = self.operations.get(operation_id)
            if known:
                if known['fingerprint'] != fingerprint:
                    raise ValueError('相同操作識別不可更改內容')
                return operation_id
            if path == '/api/select-mode':
                mode = payload.get('mode')
                if mode not in ('paper', 'hybrid', 'broker') or self.startup_mode not in (None, mode):
                    raise ValueError('本次啟動模式已固定；變更模式請結束後重新啟動')
                self.startup_mode = mode
            elif self.startup_mode is None:
                raise ValueError('請先選定本次啟動模式')
            if path == '/api/login':
                self._pending_logins[operation_id] = deepcopy(payload)
            elif path == '/api/logout':
                self._session_intent = self._authenticated_login = None
                self._pending_logins.clear()
            self.operations[operation_id] = dict(id=operation_id, instance_id=self.instance_id,
                path=path, fingerprint=fingerprint, status='queued',
                stage='等待引擎接收', steps=[], created_at=time.time(), result=None, error=None)
        try:
            return self._request(operation_id, path=path, payload=payload)
        except ValueError as error:
            with self.condition:
                self._pending_logins.pop(operation_id, None)
                self.operations[operation_id].update(status='failed', error=str(error))
            raise

    def request_shutdown(self, operation_id):
        with self.condition:
            if self.shutdown_id:
                return self.shutdown_id
            if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 100:
                raise ValueError('無效的結束操作識別')
            if operation_id in self.operations:
                raise ValueError('結束操作識別已用於其他操作')
            self.stop_intent = True
            self._session_intent = self._authenticated_login = None
            self._pending_logins.clear()
            self.shutdown_id = operation_id
            self.shutdown_deadline = time.monotonic() + self.shutdown_timeout
            self.phase, self.stage = 'closing', '已收到結束要求，等待工作台清理'
            self.operations[operation_id] = dict(id=operation_id, instance_id=self.instance_id,
                path='/api/shutdown', status='running', stage=self.stage, steps=[], error=None,
                created_at=time.time(), result=None)
            if self.process and self.process.is_alive() and self.incoming is not None:
                try:
                    self.incoming.put_nowait(dict(kind='shutdown', generation=self.generation, id=operation_id))
                except (Full, ValueError):
                    pass  # The supervisor deadline still applies if IPC is full or retiring.
            already_finished = self.finished.is_set()
        if already_finished:
            self._finish_shutdown(forced=True, reason='engine_lost')
        return operation_id

    def operation(self, operation_id):
        with self.condition:
            operation = self.operations.get(operation_id)
            if operation:
                return deepcopy({k: v for k, v in operation.items() if k not in ('payload', 'fingerprint')})
            return None

    def wait_result(self, operation_id, timeout=15):
        deadline = time.monotonic() + timeout
        with self.condition:
            while time.monotonic() < deadline:
                result = self.operation(operation_id)
                if result and result['status'] not in ('queued', 'running'):
                    return result
                self.condition.wait(max(.01, min(.2, deadline - time.monotonic())))
        raise TimeoutError('原操作尚未完成，請核對原結果')

    def preview(self, body):
        return preview_snapshot(self.snapshot(), body)

    def close(self, timeout=25):
        if self.thread.is_alive():
            if not self.shutdown_id:
                self.request_shutdown(uuid4().hex)
            self.thread.join(timeout)
        if self.thread.is_alive():
            raise RuntimeError('監督程序仍在等待原引擎退出')

    def should_exit_http(self):
        if self.phase != 'closed' or self.closed_at is None:
            return False
        return time.monotonic() - self.closed_at >= (2 if self.shutdown_acknowledged else 8)
