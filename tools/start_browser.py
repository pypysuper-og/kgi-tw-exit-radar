"""Start the local browser workbench with the private Windows Python."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from consulting_demo.server import existing_url, run_server


def default_book(home):
    if (ROOT / 'runtime').is_dir():
        return ROOT / 'runtime'
    legacy = Path.home() / '.bexit' / 'runtime'
    if legacy.is_dir():
        return legacy
    return home / 'runtime'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    home = Path(os.environ['EXIT_RADAR_HOME']).resolve()
    runtime = (args.runtime or default_book(home)).resolve()
    if args.serve:
        os.environ['EXIT_RADAR_BROKER_HOME'] = str(home)
        run_server(runtime, args.port, broker_setup_home=home)
        return 0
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
