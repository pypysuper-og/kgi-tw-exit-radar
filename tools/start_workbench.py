"""Start the Tauri workbench or an explicitly requested browser session."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from exit_radar.server import existing_url, run_desktop_backend, run_server


def prepare_broker(home):
    from exit_radar.broker_setup import BrokerSetup
    start = time.monotonic()
    print('正在檢查券商環境。首次準備需要網路，完成後可重用。', flush=True)
    setup = BrokerSetup(home, on_status=lambda message: print(
        f'券商元件 · {int(time.monotonic() - start)} 秒 · {message}', flush=True))
    return setup.prepare()['status'] == 'ready'


def default_book(home):
    if (ROOT / 'runtime').is_dir():
        return ROOT / 'runtime'
    legacy = Path.home() / '.bexit' / 'runtime'
    if legacy.is_dir():
        return legacy
    return home / 'runtime'


def start_desktop(home, runtime, port):
    if existing_url(runtime):
        print('This book is already open. To switch display modes, close the workbench first.')
        return 0
    executable = ROOT / 'desktop' / 'exit-radar.exe'
    if not executable.is_file():
        print('Tauri executable not found. Use the Windows release ZIP or start.cmd --browser.', file=sys.stderr)
        return 1
    receipt = home / f'desktop-{uuid4().hex}.json'
    env = dict(os.environ, EXIT_RADAR_NATIVE_RECEIPT=str(receipt))
    try:
        with (home / 'startup.log').open('ab') as log:
            process = subprocess.Popen(
                [str(executable), '--project', str(ROOT), '--python', sys.executable,
                 '--runtime', str(runtime), '--port', str(port)],
                cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                info = json.loads(receipt.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                info = {}
            if info.get('error'):
                print(info['error'], file=sys.stderr)
                break
            if info.get('pid') == process.pid and existing_url(runtime):
                instance = json.loads((runtime / 'instance.json').read_text(encoding='utf-8'))
                if instance['instance_id'] == info.get('instance_id'):
                    print('Tauri workbench ready.', flush=True)
                    return 0
            if process.poll() is not None:
                break
            time.sleep(.15)
    except (OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
    finally:
        receipt.unlink(missing_ok=True)
    print('Desktop could not start. See startup.log or run start.cmd --browser.', file=sys.stderr)
    return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--browser', action='store_true', help='開啟瀏覽器介面')
    parser.add_argument('--no-open', action='store_true')
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--prepare-only', action='store_true', help='只準備環境')
    options.add_argument('--skip-broker-setup', action='store_true', help='直接開啟離線功能')
    parser.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--desktop-pipe', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    home = Path(os.environ['EXIT_RADAR_HOME']).resolve()
    runtime = (args.runtime or default_book(home)).resolve()
    if args.serve or args.desktop_pipe:
        os.environ['EXIT_RADAR_BROKER_HOME'] = str(home)
        if args.desktop_pipe:
            run_desktop_backend(runtime, args.port, broker_setup_home=home)
        else:
            run_server(runtime, args.port, broker_setup_home=home)
        return 0
    url = existing_url(runtime)
    if args.prepare_only or (not url and not args.skip_broker_setup):
        prepared = prepare_broker(home)
        if args.prepare_only:
            return 0 if prepared else 1
        if not prepared:
            print('券商元件暫未就緒。可以先用展示或本機演練，也可在登入視窗重試。', flush=True)
    if not (args.browser or args.no_open):
        return start_desktop(home, runtime, args.port)
    url = existing_url(runtime)
    if not url:
        with (home / 'startup.log').open('ab') as log:
            subprocess.Popen(
                [sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                 '--serve', '--runtime', str(runtime), '--port', str(args.port)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        deadline = time.monotonic() + 30
        while not url and time.monotonic() < deadline:
            url = existing_url(runtime)
            if not url:
                time.sleep(.15)
    if not url:
        print(f'Workbench did not report readiness. See {home / "startup.log"}', file=sys.stderr)
        return 1
    url += '/'
    print(f'Workbench ready: {url}', flush=True)
    if not args.no_open and not webbrowser.open(url):
        print('Open the local address above in your browser.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
