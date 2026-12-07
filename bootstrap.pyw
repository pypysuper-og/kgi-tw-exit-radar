"""Native startup progress using only the existing Python standard library."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parent


def child_command(runtime, port, receipt, *, browser=False, no_open=False):
    command = [sys.executable, '-B', '-X', 'utf8', str(ROOT / 'launch.pyw'),
               '--runtime', str(runtime), '--port', str(port), '--startup-state', str(receipt)]
    if sys.flags.isolated:
        command.insert(1, '-I')
    if browser:
        command.append('--browser')
    if no_open:
        command.append('--no-open')
    return command


def terminal_receipt(receipt, process):
    """A living child is not readiness; a timeout never terminates an engine."""
    try:
        record = json.loads(receipt.read_text(encoding='utf-8'))
        if record['status'] in ('ready', 'failed'):
            return record
    except (OSError, ValueError, KeyError):
        pass
    code = process.poll()
    if code is not None:
        return dict(status='failed', message=f'啟動程序已結束，未確認介面就緒（{code}）。請查看 startup.log。')
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description='日內出場雷達啟動進度')
    parser.add_argument('--runtime', type=Path, default=ROOT / 'runtime')
    parser.add_argument('--port', type=int, default=8773)
    parser.add_argument('--browser', action='store_true')
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args(argv)
    runtime = args.runtime.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    receipt = runtime / ('launch-' + uuid4().hex + '.json')
    window = None
    started = time.monotonic()
    result = 1
    phase = 'bootstrap_ui'
    try:
        if not args.no_open:
            import tkinter as tk
            from tkinter import ttk
            window = tk.Tk()
            window.title('日內出場雷達 · 正在啟動')
            icon = ROOT / 'consulting_demo/static/workbench.ico'
            if icon.is_file():
                window.iconbitmap(default=str(icon))
            window.configure(background='white')
            window.resizable(False, False)
            x = max(0, (window.winfo_screenwidth() - 590) // 2)
            y = max(0, (window.winfo_screenheight() - 280) // 2)
            window.geometry(f'590x280+{x}+{y}')
            title = tk.Label(window, text='正在開啟交易工作台', background='white',
                             foreground='#00367c', font=('Microsoft JhengHei UI', 17, 'bold'))
            title.pack(anchor='w', padx=30, pady=(25, 12))
            detail = tk.Label(window, text='檢查環境並載入帳本。', background='white',
                              foreground='#334a66', font=('Microsoft JhengHei UI', 11),
                              wraplength=530, justify='left')
            detail.pack(anchor='w', padx=32)
            bar = ttk.Progressbar(window, mode='indeterminate', length=526)
            bar.pack(padx=32, pady=20)
            bar.start(20)
            elapsed = tk.Label(window, background='white', foreground='#53677f',
                               font=('Microsoft JhengHei UI', 10), wraplength=526, justify='left')
            elapsed.pack(anchor='w', padx=32)
            window.protocol('WM_DELETE_WINDOW', window.withdraw)
            window.update()
        phase = 'bootstrap_child'
        with (runtime / 'startup.log').open('a', encoding='utf-8') as log:
            process = subprocess.Popen(child_command(runtime, args.port, receipt,
                browser=args.browser, no_open=args.no_open), cwd=ROOT,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)

        def poll():
            nonlocal result
            record = terminal_receipt(receipt, process)
            if record is None and time.monotonic() - started >= 75:
                record = dict(status='failed', message='尚未確認啟動完成。背景程序未被終止；請查看啟動紀錄。')
            if record and record['status'] == 'ready':
                result = 0
                if window:
                    window.destroy()
                return True
            if record and record['status'] == 'failed':
                if window:
                    window.deiconify()
                    title.configure(text='工作台尚未完成啟動')
                    detail.configure(text=record['message'])
                    bar.stop()
                    bar.configure(mode='determinate', value=0)
                    elapsed.configure(text='紀錄：' + str(runtime / 'startup.log'))
                    button = ttk.Button(window, text='關閉提示', command=window.destroy)
                    button.pack(anchor='e', padx=32, pady=12)
                    button.focus_set()
                    window.protocol('WM_DELETE_WINDOW', window.destroy)
                else:
                    sys.stderr.write(record['message'] + '\n')
                return True
            if window:
                try:
                    current = json.loads(receipt.read_text(encoding='utf-8'))
                    detail.configure(text=current.get('message', '正在準備工作台'))
                except (OSError, ValueError):
                    pass
                elapsed.configure(text=f'已等待 {time.monotonic()-started:.1f} 秒 · 準備完成後自動開啟工作台。')
                window.after(100, poll)
            return False

        if window:
            window.after(100, poll)
            window.mainloop()
        else:
            while not poll():
                time.sleep(.1)
        return result
    except Exception as error:
        from consulting_demo.windows_support import capture_failure
        evidence = capture_failure(error, runtime, phase=phase,
                                   module='tkinter' if phase == 'bootstrap_ui' else 'pythonw')
        text = evidence['message'] + '\n\n紀錄：' + str(runtime / 'diagnostics')
        if os.name == 'nt' and not args.no_open:
            ctypes.windll.user32.MessageBoxW(None, text, '工作台無法啟動', 0x10)
        return 1
    finally:
        if window:
            try:
                window.destroy()
            except Exception:
                pass


if __name__ == '__main__':
    raise SystemExit(main())
