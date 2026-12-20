"""Local UI server with an independent engine owner and verified shutdown."""
import argparse
from contextlib import redirect_stdout
from datetime import date
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import secrets
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
from uuid import uuid4
import webbrowser

from .local_review import LocalReview, timeline as review_timeline
from .service import ApplicationService, RuntimeLock
from .supervisor import EngineSupervisor


STATIC = Path(__file__).parent / 'static'
APP_ID = 'tw-trading-workbench'


def runtime_identity(directory):
    return hashlib.sha256(os.path.normcase(str(Path(directory).resolve())).encode()).hexdigest()


def existing_url(runtime):
    try:
        data = json.loads((Path(runtime) / 'instance.json').read_text(encoding='utf-8'))
        port = data['port']
        if type(port) is not int or not 0 < port < 65536:
            return None
        base = f'http://127.0.0.1:{port}'
        with urlopen(base + '/api/health', timeout=1) as response:
            health = json.load(response)
        if (health.get('application') == APP_ID and health.get('instance_id') == data['instance_id']
                and health.get('runtime_id') == runtime_identity(runtime) and health.get('ready')):
            return base
    except (OSError, ValueError, KeyError):
        pass
    return None


class WorkbenchHTTPServer(ThreadingHTTPServer):
    # WebView loads the first page's assets in a burst alongside health and state polling.
    request_queue_size = 32


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, fmt, *args):
        pass

    def _json(self, data, status=200, download=False):
        content = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if download:
            self.send_header('Content-Disposition', 'attachment; filename="trading-workspace.json"')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _local(self):
        allowed = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
        host = self.headers.get('Host', '')
        origin = self.headers.get('Origin')
        if host not in allowed or (origin and origin not in {'http://' + value for value in allowed}):
            self._json({'detail': '只接受本機工作台請求'}, 403)
            return False
        return True

    def _review(self, target):
        if not secrets.compare_digest(self.headers.get('X-App-Token', ''), self.server.token):
            return self._json({'detail': '請重新整理工作台'}, 403)
        service = self.server.service
        expected = self.headers.get('X-App-Instance')
        if expected and expected != service.instance_id:
            return self._json({'detail': '工作台已重新啟動，請重新開啟紀錄回看'}, 409)
        active_file = (service.snapshot().get('recording') or {}).get('file')
        review = self.server.local_review
        try:
            if target.path == '/api/review/catalog':
                return self._json(review.catalog(active_file))
            query = parse_qs(target.query, max_num_fields=2)
            book, day = query['book'][0], date.fromisoformat(query['day'][0])
            segments = review.segments(book, day, active_file)
        except (KeyError, ValueError):
            return self._json({'detail': '請選擇本機帳本與錄製日期'}, 400)
        except OSError:
            return self._json({'detail': '暫時無法取得本機紀錄'}, 503)
        if not segments:
            return self._json({'detail': '這個帳本當天沒有可回看的紀錄'}, 404)
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        batch = bytearray()
        try:
            for event in review_timeline(segments, day):
                batch.extend(json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n')
                if len(batch) >= 32_768 or event['kind'] in ('segment', 'progress', 'end'):
                    self.wfile.write(batch)
                    batch.clear()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass  # Closing the viewer cancels only this read.

    def do_GET(self):
        if not self._local():
            return
        target = urlsplit(self.path)
        path = target.path
        if path in ('/api/review/catalog', '/api/review/events'):
            return self._review(target)
        service = self.server.service
        if path == '/api/health':
            return self._json(dict(application=APP_ID, instance_id=service.instance_id,
                                   runtime_id=runtime_identity(service.runtime), pid=os.getpid(),
                                   ready=service.phase == 'ready', phase=service.phase))
        if path == '/api/state':
            snapshot = {**service.snapshot(), 'token': self.server.token}
            broker_setup = getattr(self.server, 'broker_setup', None)
            if broker_setup:
                snapshot['broker_setup'] = broker_setup.snapshot()
            return self._json(snapshot)
        if path.startswith('/api/operations/'):
            expected = self.headers.get('X-App-Instance')
            if expected and expected != service.instance_id:
                return self._json({'detail': '後端已重新啟動，原操作結果需要核對'}, 409)
            operation = service.operation(path.rsplit('/', 1)[-1])
            return self._json(operation if operation else {'detail': '查無原操作結果，請核對帳本，不要重送交易'}, 200 if operation else 404)
        if path == '/api/shutdown-preview':
            state = service.snapshot()
            return self._json(dict(
                positions=[dict(symbol=u['symbol'], side=u['side'], shares=u['position'])
                           for u in state.get('units', []) if u['position']],
                active_orders=sum(not (o['terminal'] and o['filled'] == o['terminal_filled'])
                                  for o in state.get('orders', [])),
                broker_connected=False, instance_id=service.instance_id))
        if path == '/api/export':
            try:
                operation_id = service.submit('/api/export', {}, uuid4().hex)
                result = service.wait_result(operation_id)
                if result['status'] != 'succeeded':
                    raise ValueError(result['error'] or '匯出尚未完成')
                return self._json(result['result'], download=True)
            except (ValueError, TimeoutError) as error:
                return self._json({'detail': str(error)}, 409)
        if path == '/':
            target = STATIC / 'index.html'
        elif path.startswith('/static/'):
            target = (STATIC / path.removeprefix('/static/')).resolve()
            if STATIC.resolve() not in target.parents:
                return self._json({'detail': '無此檔案'}, 404)
        else:
            return self._json({'detail': '無此頁面'}, 404)
        if not target.is_file():
            return self._json({'detail': '無此檔案'}, 404)
        content = target.read_bytes()
        mime = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        self.send_response(200)
        self.send_header('Content-Type', mime + ('; charset=utf-8' if mime.startswith('text/') or mime.endswith('javascript') else ''))
        self.send_header('Content-Length', str(len(content)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self._local():
            return
        if not secrets.compare_digest(self.headers.get('X-App-Token', ''), self.server.token):
            return self._json({'detail': '請重新整理並核對工作台狀態'}, 403)
        expected = self.headers.get('X-App-Instance')
        if expected and expected != self.server.service.instance_id:
            return self._json({'detail': '後端已重新啟動，原操作結果需要核對'}, 409)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            limit = 32_000_000 if urlsplit(self.path).path in ('/api/import-recording', '/api/import-csv') else 3_000_000
            if not 0 < length <= limit:
                raise ValueError('請求內容大小不符')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('操作內容須為 JSON object')
            path = urlsplit(self.path).path
            service = self.server.service
            broker_setup = getattr(self.server, 'broker_setup', None)
            if path == '/api/prepare-broker':
                if not broker_setup or body or service.phase != 'ready':
                    raise ValueError('這個工作台目前無法準備券商元件')
                return self._json(broker_setup.start())
            if path == '/api/login' and broker_setup and broker_setup.snapshot()['status'] != 'ready':
                raise ValueError('請先準備券商元件，再登入券商')
            if path == '/api/preview':
                return self._json(service.preview(body))
            if path == '/api/shutdown-ack':
                if (service.phase != 'closed' or body.get('operation_id') != service.shutdown_id
                        or body.get('instance_id') != service.instance_id):
                    raise ValueError('尚未取得本次後端關閉確認')
                service.shutdown_acknowledged = True
                return self._json(dict(ok=True, instance_id=service.instance_id))
            request_id = body.pop('request_id', None)
            if path == '/api/shutdown':
                operation_id = service.request_shutdown(request_id)
            else:
                operation_id = service.submit(path, body, request_id)
            self._json(dict(operation_id=operation_id, instance_id=service.instance_id, status='queued'), 202)
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            self._json({'detail': str(error)}, 409)


def run_server(runtime, port=8773, open_browser=False, stop_signal=None, *,
               service_factory=EngineSupervisor, on_ready=None, reuse_existing=True, broker_setup_home=None):
    runtime = Path(runtime).resolve()
    guard = RuntimeLock(runtime)
    try:
        guard.acquire()
    except RuntimeError:
        if not reuse_existing:
            raise
        url = existing_url(runtime)
        if url:
            if open_browser:
                webbrowser.open(url)
            if sys.stdout:
                print('工作台已在執行 ' + url, flush=True)
            return
        raise
    server = None
    service = None
    try:
        server = WorkbenchHTTPServer(('127.0.0.1', port), Handler)
        server.timeout = .1
        server.token = secrets.token_urlsafe(24)
        server.local_review = LocalReview(runtime)
        service = service_factory(runtime)
        server.service = service
        if broker_setup_home is not None:
            from .broker_setup import BrokerSetup
            server.broker_setup = BrokerSetup(broker_setup_home)
        service.start()
        record = dict(application=APP_ID, instance_id=service.instance_id,
                      port=server.server_port, pid=os.getpid(), runtime_id=runtime_identity(runtime))
        record_path = runtime / 'instance.json'
        stage = runtime / ('instance-' + service.instance_id + '.tmp')
        stage.write_text(json.dumps(record), encoding='utf-8')
        stage.replace(record_path)
        if on_ready:
            on_ready(record)
        url = f'http://127.0.0.1:{server.server_port}/'
        if sys.stdout:
            print('交易工作台 ' + url, flush=True)
        if open_browser:
            webbrowser.open(url)
        while not service.should_exit_http():
            if stop_signal and stop_signal.is_set() and not service.shutdown_id:
                service.request_shutdown(uuid4().hex)
            try:
                server.handle_request()
            except KeyboardInterrupt:
                service.request_shutdown(uuid4().hex)
    finally:
        if service:
            service.close()
        if server:
            server.server_close()
        if not service or not service.thread.is_alive():
            guard.release()


def run_desktop_backend(runtime, port, *, broker_setup_home=None):
    """A private pipe carries the launch receipt and owns the server lifetime."""
    receipt_stream = sys.stdout
    stop = threading.Event()

    def wait_for_host():
        try:
            if os.name == 'nt':
                import ctypes
                import msvcrt
                from ctypes import wintypes
                # Leave the inherited pipe idle while multiprocessing starts
                # or replaces an engine. A synchronous read can block it.
                peek = ctypes.WinDLL('kernel32').PeekNamedPipe
                pointer = ctypes.POINTER(wintypes.DWORD)
                peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                 pointer, pointer, pointer]
                peek.restype = wintypes.BOOL
                pipe = msvcrt.get_osfhandle(sys.stdin.fileno())
                available = wintypes.DWORD()
                while peek(pipe, None, 0, None, ctypes.byref(available), None) and not available.value:
                    if stop.wait(.25):
                        break
            else:
                os.read(sys.stdin.fileno(), 1)
        finally:
            stop.set()

    def ready(record):
        print(json.dumps(record), file=receipt_stream, flush=True)
        threading.Thread(target=wait_for_host, name='tauri-lifeline', daemon=True).start()

    with redirect_stdout(sys.stderr):
        try:
            run_server(runtime, port, stop_signal=stop, on_ready=ready, reuse_existing=False,
                       broker_setup_home=broker_setup_home)
        except Exception as error:
            try:
                print(json.dumps({'error': str(error)}), file=receipt_stream, flush=True)
            except OSError:
                pass
            raise


def main():
    parser = argparse.ArgumentParser(description='台股整股多空交易工作台')
    parser.add_argument('--port', type=int, default=8773)
    parser.add_argument('--runtime', type=Path, default=Path(__file__).resolve().parents[1] / 'runtime')
    parser.add_argument('--open', action='store_true', help='啟動後開啟瀏覽器')
    parser.add_argument('--desktop-pipe', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.desktop_pipe:
        run_desktop_backend(args.runtime, args.port)
    else:
        run_server(args.runtime, args.port, args.open)


if __name__ == '__main__':
    main()
