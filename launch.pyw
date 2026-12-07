"""Windows windowless entry point. Runtime startup never installs packages."""
import argparse
import ctypes
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import time
import webbrowser

def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description='啟動日內出場雷達')
    parser.add_argument('--runtime', type=Path, default=root / 'runtime')
    parser.add_argument('--port', type=int, default=8773)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--browser', action='store_true', help='使用瀏覽器入口')
    parser.add_argument('--startup-state', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    runtime = args.runtime.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    log_path = runtime / 'startup.log'
    from consulting_demo.startup import StartupProgress
    progress = StartupProgress(args.startup_state, runtime)
    try:
        progress('environment', '檢查 Python 與工作台環境')
        if sys.stdout is None:
            sys.stdout = open(os.devnull, 'w', encoding='utf-8')
        if sys.stderr is None:
            sys.stderr = open(os.devnull, 'w', encoding='utf-8')
        progress('loading_application', '載入工作台元件')
        from consulting_demo.server import existing_url
        if not args.no_open and not args.browser:
            from consulting_demo.desktop import run_desktop
            return run_desktop(runtime, args.port, on_startup=progress)
        url = existing_url(runtime)
        if not url:
            progress('engine', '啟動交易引擎並讀取帳本')
            # A single-instance OS lock in run.py protects the ledger even when
            # two shortcuts are clicked together. No PID lookup or force kill.
            with log_path.open('a', encoding='utf-8') as log:
                log.write('\n啟動 ' + datetime.now().isoformat() + '\n')
                log.flush()
                child = subprocess.Popen(
                    [sys.executable, *(['-I'] if sys.flags.isolated else []), '-X', 'utf8', str(root / 'run.py'),
                     '--runtime', str(runtime), '--port', str(args.port)],
                    cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                url = existing_url(runtime)
                if url:
                    break
                code = child.poll()
                if code is not None:
                    raise RuntimeError('後端未就緒，啟動程序結束碼：' + str(code))
                time.sleep(.15)
            if not url:
                raise RuntimeError('初始化尚未完成，請查看啟動記錄；不要重複啟動或強制刪除帳本')
        if not args.no_open:
            progress('opening_browser', '本機服務已就緒，正在開啟瀏覽器')
            webbrowser.open(url)
        progress('ready', '工作台已就緒')
        return 0
    except Exception as error:
        from consulting_demo.windows_support import capture_failure
        evidence = capture_failure(error, runtime, phase='startup_' + progress.stage,
                                   module='webview' if progress.stage in ('webview', 'interface') else 'local_engine')
        progress('failed', evidence['message'] + ' 請查看 startup.log 與 diagnostics。')
        text = evidence['message'] + '\n\n啟動記錄：' + str(log_path)
        with log_path.open('a', encoding='utf-8') as log:
            log.write(text + '\n' + type(error).__name__ + ': ' + str(error) + '\n')
        if not args.no_open and not args.startup_state and os.name == 'nt':
            ctypes.windll.user32.MessageBoxW(None, text, '交易工作台無法啟動', 0x10)
        return 1


if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    raise SystemExit(main())
