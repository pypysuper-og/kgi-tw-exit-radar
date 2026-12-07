"""Process-local native search paths for the first-run installed runtime."""
import os
from pathlib import Path

_directories = {}


def installed_browser():
    value = os.environ.get('BEXIT_WEBVIEW2')
    if not value:
        return None
    path = Path(value).resolve()
    if not (path / 'msedgewebview2.exe').is_file():
        raise RuntimeError('桌面元件不完整，請重新執行環境安裝；原帳本會保留')
    return path


def prepare_native():
    path = installed_browser()
    if path and os.name == 'nt' and str(path) not in _directories:
        # Keep the cookie alive, including for the SDK actor in its own process.
        _directories[str(path)] = os.add_dll_directory(str(path))
    return path
