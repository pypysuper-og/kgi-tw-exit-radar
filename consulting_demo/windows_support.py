"""Read-only Windows delivery inventory and evidence for actual load failures.

No policy changes, target execution, signing, uploads or broker imports occur here.
Local Authenticode status is never a Smart App Control verdict.
"""
from datetime import datetime, timezone
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from uuid import uuid4


def system_powershell():
    import ctypes
    from ctypes import wintypes
    api = ctypes.windll.kernel32.GetSystemDirectoryW
    api.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    api.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = api(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError('Windows system directory unavailable')
    return Path(buffer.value) / 'WindowsPowerShell/v1.0/powershell.exe'


def powershell(script, *, environment=None, timeout=8):
    if os.name != 'nt':
        return dict(unavailable='Windows host required')
    try:
        executable = system_powershell()
    except OSError:
        return dict(unavailable='Windows system host unavailable')
    env = dict(os.environ)
    # A PowerShell 7 caller can otherwise make Windows PowerShell 5 load its
    # incompatible module manifests. Inspection uses only the OS host's modules.
    env['PSModulePath'] = str(executable.parent / 'Modules')
    env['SystemRoot'] = str(executable.parents[3])
    env.update(environment or {})
    try:
        result = subprocess.run([str(executable), '-NoProfile', '-NonInteractive', '-Command', script],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            encoding='utf-8-sig', errors='replace', creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            return dict(unavailable='PowerShell inspection failed', exit_code=result.returncode,
                        detail=result.stderr.strip()[-600:])
        return json.loads(result.stdout.lstrip('\ufeff'))
    except subprocess.TimeoutExpired:
        return dict(unavailable='Inspection timeout')
    except (OSError, ValueError):
        return dict(unavailable='Inspection unavailable')


SIGNATURE_QUERY = r'''
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$s=Get-AuthenticodeSignature -LiteralPath $env:TW_ARTIFACT_PATH -ErrorAction Stop
@{status=$s.Status.ToString();type=$s.SignatureType.ToString();signer=$s.SignerCertificate.Subject;timestamp=$s.TimeStamperCertificate.Subject}|ConvertTo-Json -Compress
'''


def signature(path, timeout=8):
    return powershell(SIGNATURE_QUERY, environment={'TW_ARTIFACT_PATH': str(path)}, timeout=timeout)


def artifact_kind(path):
    """Detect PE regardless of suffix; browser JS and Python source are separate."""
    with path.open('rb') as stream:
        header = stream.read(64)
        if len(header) == 64 and header[:2] == b'MZ':
            offset = struct.unpack_from('<I', header, 60)[0]
            if 64 <= offset <= path.stat().st_size - 4:
                stream.seek(offset)
                if stream.read(4) == b'PE\x00\x00':
                    return 'PE'
    suffix = path.suffix.lower()
    if suffix in ('.ps1', '.psm1', '.psd1', '.vbs', '.vbe', '.wsf'):
        return 'script_candidate'
    if suffix in ('.cmd', '.bat'):
        return 'batch_host_review'
    if suffix in ('.msi', '.msix', '.appx', '.cat', '.msp', '.msixbundle', '.appxbundle'):
        return 'package'
    if suffix in ('.zip', '.7z', '.cab', '.whl'):
        return 'archive'
    if suffix in ('.exe', '.dll', '.pyd', '.node', '.sys', '.ocx'):
        return 'unrecognized_native'
    if suffix in ('.py', '.pyw'):
        return 'python_source'
    if suffix in ('.js', '.jse'):
        return 'browser_source' if 'static' in path.parts else 'script_host_review'
    return None


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def artifact_read_lock(path):
    """Keep the selected Windows file from being rewritten or replaced mid-scan."""
    if os.name != 'nt':
        yield
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


def inventory(artifact, output, *, max_files=10000, seconds=120, per_file_seconds=8,
              inspect_signature=signature):
    """Write each completed record immediately and bound every signature call."""
    root, output = Path(artifact).absolute(), Path(output).absolute()
    if not root.exists():
        raise ValueError('Artifact path does not exist')
    if output.exists() or output.with_suffix('.jsonl').exists():
        raise ValueError('Choose a new inventory output; existing evidence is not overwritten')
    output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = output.with_suffix('.jsonl')
    deadline = time.monotonic() + seconds
    records, issues, visited = [], [], 0
    pending = [root]
    excluded = {'.git', '__pycache__', 'runtime', '.pytest_cache'}
    with checkpoint.open('x', encoding='utf-8') as progress:
        while pending:
            if visited >= max_files or time.monotonic() >= deadline:
                issues.append(dict(reason='file_or_time_budget_exceeded', remaining_items=len(pending)))
                break
            path = pending.pop()
            try:
                info = path.lstat()
                if path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
                    issues.append(dict(path=str(path), reason='reparse_point_not_followed'))
                    continue
                if path.is_dir():
                    pending.extend(sorted((p for p in path.iterdir() if p.name not in excluded), reverse=True))
                    continue
                if path in (output, checkpoint) or path.name.lower().startswith('.env'):
                    continue
                visited += 1
                kind = artifact_kind(path)
                if not kind:
                    continue
                with artifact_read_lock(path):
                    record = dict(path=str(path), kind=kind, sha256=sha256(path),
                                  signature=dict(status='not_applicable'), SACCompatibility='NOT_TESTED')
                    if kind in ('PE', 'script_candidate', 'package'):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            record['signature'] = dict(unavailable='Overall time budget exhausted')
                        else:
                            record['signature'] = inspect_signature(path, timeout=min(per_file_seconds, remaining))
                        if record['signature'].get('unavailable'):
                            issues.append(dict(path=str(path), reason=record['signature']['unavailable']))
                if kind in ('archive', 'package'):
                    issues.append(dict(path=str(path), reason='nested_payload_not_expanded'))
                if kind == 'unrecognized_native':
                    issues.append(dict(path=str(path), reason='native_image_header_not_recognized'))
                records.append(record)
                progress.write(json.dumps(record, ensure_ascii=False) + '\n')
                progress.flush()
            except OSError as error:
                issues.append(dict(path=str(path), reason=type(error).__name__))
    if not records and not issues:
        issues.append(dict(reason='no_inspectable_artifacts'))
    report = dict(schema_version=1, generated_at=datetime.now(timezone.utc).isoformat(),
                  root=str(root), SACCompatibility='NOT_TESTED', evidence='local_signature_inventory',
                  coverage='Selected filesystem only; archives are not expanded; source files do not all use Authenticode',
                  scan_complete=not issues, files_visited=visited, max_files=max_files,
                  signing_candidates=sum(r['kind'] in ('PE', 'script_candidate', 'package') for r in records),
                  time_budget_seconds=seconds, files=records, issues=issues,
                  local_signature_issues=sum(r['signature'].get('status') not in ('Valid', 'not_applicable')
                                            for r in records if not r['signature'].get('unavailable')))
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def failure_details(error, *, phase, module='', redact=lambda value: value):
    chain, current, seen = [], error, set()
    while current is not None and len(chain) < 5 and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = (getattr(current, 'InnerException', None) or
                   getattr(current, '__cause__', None) or getattr(current, '__context__', None))
    codes = set()
    for item in chain:
        for field in ('winerror', 'errno', 'HResult'):
            value = getattr(item, field, None)
            if isinstance(value, int):
                codes.add(value & 0xffffffff)
    blocked = bool(codes & {577, 1260, 0x80070241, 0x800704ec, 0x800711c7})
    load_failure = blocked or bool(codes & {126, 127, 193, 1114, 0x8007007e, 0x8007007f,
                                           0x800700c1, 0x8007045a, 0x8007000b}) or any(isinstance(e, (ImportError, ModuleNotFoundError)) or
        type(e).__name__ in ('FileLoadException', 'DllNotFoundException', 'BadImageFormatException') for e in chain)
    category = 'application_control' if blocked else 'dependency_load' if load_failure else 'runtime_error'
    message = {'application_control': 'Windows 應用程式控制阻擋元件載入；請核對診斷紀錄與對應政策事件。',
               'dependency_load': '必要元件載入失敗；請核對環境與診斷紀錄。',
               'runtime_error': '程式未完成目前步驟；請查看診斷紀錄。'}[category]
    files = []
    for item in chain:
        filename = getattr(item, 'filename', None) or getattr(item, 'FileName', None)
        if isinstance(filename, str):
            candidate = Path(filename)
            record = dict(path=redact(filename))
            try:
                if candidate.is_absolute() and candidate.is_file() and artifact_kind(candidate) in ('PE', 'unrecognized_native'):
                    record['sha256'] = sha256(candidate)
            except OSError:
                pass
            files.append(record)
    return dict(schema_version=1, at=datetime.now(timezone.utc).isoformat(), phase=phase, module=module,
                category=category, message=message, codes=sorted(codes), files=files,
                errors=[dict(type=type(e).__name__, detail=redact(str(e))[:400]) for e in chain],
                policy_attribution='not_established', SACCompatibility='NOT_TESTED',
                action='保留帳本；檢查 runtime/diagnostics 與相符 Code Integrity 事件。不要降低 Windows 防護。')


def capture_failure(error, runtime, *, phase, module='', redact=lambda value: value):
    record = failure_details(error, phase=phase, module=module, redact=redact)
    try:
        folder = Path(runtime) / 'diagnostics'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ('load-' + uuid4().hex + '.json')
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        record['report'] = path.name
    except OSError:
        record['report_error'] = 'Diagnostic storage unavailable'
    return record


CONTEXT_QUERY = r'''
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$sac=$null; $policies=$null; $policyError=$null; $events=@(); $eventError=$null; $eventNote=$null
try {$sac=(Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name VerifiedAndReputablePolicyState -ErrorAction Stop).VerifiedAndReputablePolicyState} catch {}
try {$raw=& "$env:SystemRoot\System32\citool.exe" -lp -json 2>$null; if ($LASTEXITCODE -eq 0) {$policies=$raw|ConvertFrom-Json} else {$policyError=$LASTEXITCODE}} catch {$policyError='unavailable'}
try {
 $start=[DateTime]::Parse($env:TW_EVENT_START).ToUniversalTime()
 $roots=$env:TW_EVENT_ROOTS|ConvertFrom-Json
 $events=@(Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-CodeIntegrity/Operational';Id=3076,3077,3089;StartTime=$start} -MaxEvents 100 -ErrorAction Stop | ForEach-Object {
  $xml=[xml]$_.ToXml();$data=@{}
  foreach ($d in $xml.Event.EventData.Data) {$data[[string]$d.Name]=[string]$d.'#text'}
  $match=$false
  foreach ($v in $data.Values) {foreach ($r in $roots) {if ($v.StartsWith($r,[StringComparison]::OrdinalIgnoreCase)) {$match=$true}}}
  if ($match) {@{id=$_.Id;at=$_.TimeCreated.ToUniversalTime().ToString('o');file=$data['FileName'];process=$data['ProcessName'];policy=$data['PolicyName'];policy_id=$data['PolicyID'];status=$data['Status']}}
 })
} catch {if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') {$eventNote='No matching events in the selected time window'} else {$eventError='Event log access or query unavailable'}}
@{windows=[Environment]::OSVersion.Version.ToString();sac_registry_hint=$sac;policies=$policies;policy_error=$policyError;events=$events;event_error=$eventError;event_query_note=$eventNote;SACCompatibility='NOT_TESTED'}|ConvertTo-Json -Depth 12 -Compress
'''


def event_roots(roots):
    """Code Integrity often records NT device paths rather than drive letters."""
    paths = [str(Path(p).absolute()) for p in roots]
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        query = ctypes.windll.kernel32.QueryDosDeviceW
        query.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        query.restype = wintypes.DWORD
        for path in list(paths):
            drive = Path(path).drive
            if len(drive) != 2 or drive[1] != ':':
                continue
            buffer = ctypes.create_unicode_buffer(32768)
            if query(drive, buffer, len(buffer)):
                paths.append(buffer.value + path[len(drive):])
    return list(dict.fromkeys(paths))


def windows_context(roots, *, since=None, timeout=8):
    start = since or datetime.fromtimestamp(time.time()-60, timezone.utc).isoformat()
    return powershell(CONTEXT_QUERY, environment={'TW_EVENT_START': start,
        'TW_EVENT_ROOTS': json.dumps(event_roots(roots))}, timeout=timeout)
