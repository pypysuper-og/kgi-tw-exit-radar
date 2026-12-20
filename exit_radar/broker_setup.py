"""Prepare the optional Windows broker packages without starting a session."""

from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZipFile

from .service import RuntimeLock


TOOLS = Path(__file__).resolve().parents[1] / 'tools'
CHECK_SDK = """
import ctypes
from importlib.metadata import distribution
from pathlib import Path
import sys
target = Path(sys.argv[1])
sys.path.append(str(target))
assert distribution('kgisuperpy').version == '2.1.2'
root = target / 'kgisuperpy'
assert (root / '__init__.py').is_file()
for name in (
    'pushClient/PushClient_Win.dll', 'pushClient/tradecom_windows_bridge64.dll',
    'marketdata/starwave/StarWaveCAPI_64.dll',
):
    print('Checking ' + name, flush=True)
    ctypes.WinDLL(str(root / name))
"""


def verify_digest(path, expected):
    with path.open('rb') as source:
        if file_digest(source, 'sha256').hexdigest() != expected:
            raise ValueError('下載檔案校驗失敗')


def broker_store(home):
    key = sha256((TOOLS / 'broker-requirements.txt').read_bytes() + sys.version.encode()).hexdigest()[:12]
    return Path(home) / 'broker' / key


def ready_broker(home):
    for directory in sorted(broker_store(home).glob('sdk-*')):
        if (directory / '.ready').is_file() and (directory / 'kgisuperpy' / '__init__.py').is_file():
            return directory
    return None


def _activate_verified(target, final):
    """Windows can hold a just-checked DLL open briefly after its process exits."""
    delays = (0.25, 0.75, 2.0, 4.0)
    for attempt in range(len(delays) + 1):
        try:
            target.rename(final)
            return
        except PermissionError as error:
            if (getattr(error, 'winerror', None) not in (5, 32, 33)
                    or attempt == len(delays) or final.exists()):
                raise
            time.sleep(delays[attempt])


class BrokerSetup:
    def __init__(self, home, *, on_status=None):
        self.home = Path(home)
        self.requirements = TOOLS / 'broker-requirements.txt'
        self.store = broker_store(self.home)
        self._guard = threading.Lock()
        self._on_status = on_status
        self._status = {'status': 'missing', 'message': '需要券商行情或交易時，請先準備券商元件。'}
        self._attach_cached()

    def snapshot(self):
        with self._guard:
            return self._status.copy()

    def _set(self, status, message):
        with self._guard:
            self._status = {'status': status, 'message': message}
        if self._on_status:
            self._on_status(message)

    def _ready(self):
        self._set('ready', '券商元件已就緒。請自行登入並完成帳號確認。')

    def _attach_cached(self):
        if ready_broker(self.home):
            self._ready()
            return True
        return False

    def _begin(self):
        with self._guard:
            if self._status['status'] not in {'missing', 'failed'}:
                return False
            self._status = {'status': 'preparing', 'message': '正在檢查券商元件…'}
        return True

    def start(self):
        if self._begin():
            threading.Thread(target=self._prepare, daemon=True, name='broker-setup').start()
        return self.snapshot()

    def prepare(self):
        """Run the same preparation before launching the workbench."""
        if self._begin():
            self._prepare()
        return self.snapshot()

    def _obtain_uv(self, stage):
        pin = json.loads((TOOLS / 'uv-provenance.json').read_text(encoding='utf-8'))
        archive = stage / 'uv.zip'
        deadline = time.monotonic() + 90
        with urlopen(pin['archive_url'], timeout=15) as source, archive.open('xb') as target:
            while chunk := source.read(64 * 1024):
                if time.monotonic() > deadline or target.tell() + len(chunk) > 32_000_000:
                    raise TimeoutError('券商準備工具下載未完成')
                target.write(chunk)
        verify_digest(archive, pin['archive_sha256'])
        uv = stage / 'uv.exe'
        with ZipFile(archive) as package:
            uv.write_bytes(package.read('uv.exe'))
        verify_digest(uv, pin['executable_sha256'])
        return uv

    def _prepare(self):
        lock = RuntimeLock(self.store)
        phase = '檢查安裝狀態'
        acquired = False
        try:
            lock.acquire()
            acquired = True
            if self._attach_cached():
                return
            with TemporaryDirectory(prefix='stage-', dir=self.store) as directory:
                stage = Path(directory)
                phase = '下載並驗證準備工具'
                self._set('preparing', phase + '…')
                uv = self._obtain_uv(stage)
                target = stage / 'packages'
                phase = '安裝鎖定的券商元件'
                self._set('preparing', phase + '…')
                env = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith(('UV_', 'PIP_', 'PYTHON'))}
                with (self.home / 'broker-setup.log').open('ab') as log:
                    subprocess.run(
                        [str(uv), '--no-config', '--no-python-downloads', '--no-progress',
                         '--cache-dir', str(self.home / 'uv-cache'), 'pip', 'sync',
                         '--python', sys.executable, '--target', str(target), '--link-mode', 'copy',
                         '--require-hashes', '--only-binary', ':all:', str(self.requirements)],
                        cwd=stage, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        check=True, timeout=480, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    phase = '檢查券商元件及原生函式庫'
                    self._set('preparing', phase + '…')
                    subprocess.run(
                        [sys.executable, '-I', '-B', '-u', '-X', 'utf8', '-c', CHECK_SDK, str(target)],
                        cwd=stage, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        check=True, timeout=90, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                phase = '寫入券商元件驗證結果'
                (target / '.ready').touch(exist_ok=False)
                final = self.store / ('sdk-' + uuid4().hex[:12])
                phase = '啟用已驗證的券商元件'
                self._set('preparing', phase + '…')
                _activate_verified(target, final)
                self._ready()
        except Exception as error:
            try:
                with (self.home / 'broker-setup.log').open('a', encoding='utf-8') as log:
                    code = getattr(error, 'winerror', None)
                    detail = f' (winerror={code})' if code is not None else ''
                    log.write(f'{phase}: {type(error).__name__}{detail}\n')
            except OSError:
                pass
            self._set('failed', f'{phase}未完成。請查看 broker-setup.log，確認後可重試。')
        finally:
            if acquired:
                lock.release()
