"""Native WebView2 window over the same local workbench and shutdown contract."""
import json
import os
from pathlib import Path
import threading
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from .server import existing_url, run_server
from .service import RuntimeLock


TITLE = '日內出場雷達 · SuperPy'
ICON = Path(__file__).with_name('static') / 'workbench.ico'


def portable_browser(root):
    root = Path(root)
    if not (root / 'PORTABLE.json').is_file():
        return None
    browser = root / 'webview2'
    if not (browser / 'msedgewebview2.exe').is_file():
        raise RuntimeError('可攜版的 WebView2 檔案不完整，請重新完整解壓縮發行包')
    return browser.resolve()


def read_json(url):
    with urlopen(url, timeout=2) as response:
        return json.load(response)


class DesktopBridge:
    def __init__(self, url, instance_id, backend_thread):
        self._url, self._instance_id = url, instance_id
        self._backend_thread = backend_thread
        self._window = None
        self._allow_close = False
        self._close_requested = False
        self._close_prompt_open = False
        self._stop_signal = None

    def finish_close(self, instance_id, stop=False):
        if instance_id != self._instance_id:
            return False
        if stop and self._stop_signal is not None and self._backend_thread is not None:
            self._stop_signal.set()
        else:
            try:
                read_json(self._url + '/api/health')
                return False
            except OSError:
                pass
        if self._backend_thread:
            self._backend_thread.join(25 if stop else 3)
            if self._backend_thread.is_alive() and not stop:
                return False
        self._allow_close = True
        self._window.destroy()
        return True

    def request_close(self):
        self._window.destroy()
        return dict(requested=True)

    def save_file(self, filename, text):
        import webview
        if not isinstance(text, str) or len(text.encode('utf-8')) > 30_000_000:
            raise ValueError('匯出資料過大')
        filename = Path(filename).name
        chosen = self._window.create_file_dialog(webview.FileDialog.SAVE,
                    save_filename=filename, file_types=('JSON / JSONL (*.json;*.jsonl)',))
        if not chosen:
            return dict(saved=False)
        target = Path(chosen[0] if isinstance(chosen, (tuple, list)) else chosen)
        target.write_text(text, encoding='utf-8')
        return dict(saved=True, filename=target.name)


def run_desktop(runtime, port=8773, *, ready_callback=None, hidden=False, service_factory=None, on_startup=None):
    progress = on_startup or (lambda stage, message: None)
    progress('webview', '準備桌面顯示元件 WebView2')
    from .native_runtime import prepare_native
    installed = prepare_native()
    import webview
    browser = installed or portable_browser(Path(__file__).resolve().parents[1])
    if browser:
        webview.settings['WEBVIEW2_RUNTIME_PATH'] = str(browser)
    runtime = Path(runtime).resolve()
    guard = RuntimeLock(runtime)
    guard.path = runtime / 'desktop.lock'
    try:
        guard.acquire()
    except RuntimeError:
        if os.name == 'nt':
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, '這個工作台視窗已經開啟，請切回原視窗。', TITLE, 0x40)
        progress('ready', '工作台已經開啟，請切回原視窗')
        return 0
    backend_thread = None
    stop_signal = threading.Event()
    errors = []
    url = existing_url(runtime)
    try:
        if not url:
            progress('engine', '啟動獨立交易引擎並讀取帳本')
            def backend():
                try:
                    options = dict(service_factory=service_factory) if service_factory else {}
                    run_server(runtime, port, stop_signal=stop_signal, **options)
                except Exception as error:
                    errors.append(error)
            backend_thread = threading.Thread(target=backend, name='local-workbench-server', daemon=False)
            backend_thread.start()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                url = existing_url(runtime)
                if url:
                    break
                if errors:
                    raise errors[0]
                time.sleep(.1)
            if not url:
                raise RuntimeError('本機服務尚未就緒，請查看啟動紀錄')
        instance_id = read_json(url + '/api/health')['instance_id']
        progress('interface', '帳本與本機服務已就緒，正在載入操作介面')
        bridge = DesktopBridge(url, instance_id, backend_thread)
        window = webview.create_window(TITLE, url, js_api=bridge,
                    width=1440, height=1000, min_size=(1120, 760), background_color='#f4f7fb',
                    text_select=True, hidden=hidden)
        bridge._window = window
        bridge._stop_signal = stop_signal

        def closing():
            if bridge._allow_close:
                return True
            if bridge._close_prompt_open:
                return False
            if not bridge._close_requested:
                bridge._close_requested = True
                threading.Thread(target=lambda: window.run_js(
                    'window.requestDesktopClose && window.requestDesktopClose()'), daemon=True).start()
                return False
            bridge._close_prompt_open = True

            def confirm_exit():
                try:
                    if window.create_confirmation_dialog('結束日內出場雷達',
                            '結束視窗並要求本機引擎停止？下次開啟請核對帳本、券商委託和庫存。'):
                        bridge._allow_close = True
                        window.destroy()
                finally:
                    bridge._close_prompt_open = False

            threading.Thread(target=confirm_exit, daemon=True).start()
            return False
        window.events.closing += closing
        window.events.loaded += lambda: progress('ready', '操作介面已載入，工作台準備完成')
        def ready():
            if ready_callback:
                ready_callback(window, bridge, url)
        webview.start(ready, gui='edgechromium', debug=False, icon=str(ICON))
        return 0
    finally:
        # A renderer/startup failure still stops only this runtime's identified backend.
        if backend_thread and backend_thread.is_alive():
            stop_signal.set()
            try:
                backend_thread.join(25)
                if backend_thread.is_alive():
                    raise RuntimeError('視窗已停止，但後端尚未確認結束；請保留資料核對')
            finally:
                guard.release()
        else:
            guard.release()
