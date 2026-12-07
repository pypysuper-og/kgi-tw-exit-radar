"""Verify a newly installed environment without creating a brokerage login."""
import argparse
import ctypes
import hashlib
import importlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import sys
import tomllib


def verify(root, environment, browser):
    root, environment, browser = (Path(p).resolve() for p in (root, environment, browser))
    if not sys.flags.isolated or not sys.flags.no_user_site:
        raise RuntimeError('Interpreter isolation is required')
    if Path(sys.prefix).resolve() != environment:
        raise RuntimeError('Wrong application environment')
    lock = tomllib.loads((root / 'uv.lock').read_text(encoding='utf-8'))
    versions = {p['name'].lower().replace('_', '-'): p['version'] for p in lock['package']}
    packages = []
    for dist in metadata.distributions(path=[str(environment / 'Lib/site-packages')]):
        name = dist.metadata['Name'].lower().replace('_', '-')
        if versions.get(name) != dist.version:
            raise RuntimeError('Package version differs from lock: ' + name)
        packages.append(name)
    if not {'pywebview', 'pythonnet', 'kgisuperpy', 'tzdata'} <= set(packages):
        raise RuntimeError('Required dependencies are missing')
    from consulting_demo.native_runtime import prepare_native
    if prepare_native() != browser:
        raise RuntimeError('Wrong native runtime')
    for name in ('tkinter', 'sqlite3', 'ssl', 'webview', 'clr', 'pandas', 'kgisuperpy'):
        importlib.import_module(name)
    import tkinter
    window = tkinter.Tk()
    window.withdraw()
    window.destroy()
    handles = [ctypes.WinDLL(str(environment / 'Lib/site-packages/kgisuperpy' / name)) for name in
               ('pushClient/PushClient_Win.dll', 'pushClient/tradecom_windows_bridge64.dll',
                'marketdata/starwave/StarWaveCAPI_64.dll')]
    maximum = max((len(os.path.join(base, name).encode('utf-16-le')) // 2
                   for base, _, names in os.walk(environment) for name in names), default=0)
    if maximum > 240:
        raise RuntimeError('Installed environment path exceeds 240 characters')
    return dict(verified=True, python=sys.version.split()[0], packages=len(packages),
                environment=str(environment), browser=str(browser), maximum_installed_path=maximum,
                lock_sha256=hashlib.sha256((root / 'uv.lock').read_bytes()).hexdigest(),
                broker_login=False, real_orders=False, SACCompatibility='NOT_TESTED')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--environment', required=True, type=Path)
    parser.add_argument('--browser', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    result = verify(args.root, args.environment, args.browser)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Environment verified; no brokerage login or orders')
