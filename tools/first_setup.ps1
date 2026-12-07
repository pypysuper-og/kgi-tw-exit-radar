param([int]$Port=8773, [string]$Runtime='', [string]$DataHome='',
      [switch]$NoUI, [switch]$NoOpen, [switch]$Browser, [switch]$InstallOnly)
$ErrorActionPreference='Stop'
$env:PSModulePath=[IO.Path]::Combine($env:SystemRoot,'System32\WindowsPowerShell\v1.0\Modules')
$root=Split-Path -Parent $PSScriptRoot
$stateDir=Join-Path $root '.setup'
$script:form=$null; $script:cancelled=$false; $script:stage='preflight'
$locks=New-Object 'System.Collections.Generic.List[IDisposable]'
$status=[ordered]@{schema_version=1;stage='preflight';installed=$false;verified=$false;SACCompatibility='NOT_TESTED'}
$failed=$false

function Pulse {
    if ($script:form) { [Windows.Forms.Application]::DoEvents() }
    if ($script:cancelled) { throw '環境準備已取消；下次開啟可重試，原帳本不受影響。' }
}
function Progress([string]$text) {
    if (-not $NoUI -and -not $NoOpen) {
        if (-not $script:form) {
            Add-Type -AssemblyName System.Windows.Forms
            Add-Type -AssemblyName System.Drawing
            $script:form=New-Object Windows.Forms.Form
            $script:form.Text='日內出場雷達 · 首次環境準備'
            $script:form.Size=New-Object Drawing.Size(620,260)
            $script:form.StartPosition='CenterScreen'; $script:form.FormBorderStyle='FixedDialog'
            $script:form.MaximizeBox=$false
            $script:form.Icon=New-Object Drawing.Icon((Join-Path $root 'consulting_demo\static\workbench.ico'))
            $script:form.Font=New-Object Drawing.Font('Microsoft JhengHei UI',11)
            $script:label=New-Object Windows.Forms.Label
            $script:label.SetBounds(25,20,550,85)
            $bar=New-Object Windows.Forms.ProgressBar
            $bar.SetBounds(25,125,550,20); $bar.Style='Marquee'
            $hint=New-Object Windows.Forms.Label
            $hint.SetBounds(25,160,550,40); $hint.Text='第一次需連網下載，完成後自動開啟；不會登入券商。'
            $script:form.Controls.AddRange(@($script:label,$bar,$hint))
            $script:form.Add_FormClosing({$script:cancelled=$true})
            $script:form.Show()
        }
        $script:label.Text=$text
    }
    Write-Output $text
    Pulse
}
function Sha([string]$file) { (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant() }
function Quote([string]$value) { '"'+(($value -replace '(\\*)"','$1$1\"') -replace '(\\+)$','$1$1')+'"' }
function Lock([string]$path) {
    $deadline=[DateTime]::UtcNow.AddMinutes(20)
    $announced=$false
    while ($true) {
        try { $handle=[IO.File]::Open($path,'OpenOrCreate','ReadWrite','None'); $locks.Add($handle); return }
        catch [IO.IOException] {
            if ([DateTime]::UtcNow -ge $deadline) { throw '另一個安裝程序仍在執行；請稍後重開，不要刪除鎖檔。' }
            if (-not $announced) { Progress '另一個啟動程序正在準備環境，正在等待完成。'; $announced=$true }
            Pulse; [Threading.Thread]::Sleep(150)
        }
    }
}
function Child([string]$exe, [string[]]$arguments, [int]$seconds=1200) {
    $info=New-Object Diagnostics.ProcessStartInfo
    $info.FileName=$exe; $info.Arguments=($arguments | ForEach-Object { Quote $_ }) -join ' '
    $info.WorkingDirectory=$root; $info.UseShellExecute=$false; $info.CreateNoWindow=$true
    $info.RedirectStandardOutput=$true; $info.RedirectStandardError=$true
    $info.StandardOutputEncoding=[Text.Encoding]::UTF8; $info.StandardErrorEncoding=[Text.Encoding]::UTF8
    if ([IO.Path]::GetFileName($exe) -eq 'expand.exe') {
        $info.StandardOutputEncoding=[Text.Encoding]::Default; $info.StandardErrorEncoding=[Text.Encoding]::Default
    }
    $process=[Diagnostics.Process]::Start($info)
    $deadline=[DateTime]::UtcNow.AddSeconds($seconds)
    $readers=@($process.StandardOutput,$process.StandardError)
    $pending=@($readers[0].ReadLineAsync(),$readers[1].ReadLineAsync())
    try {
        while (-not $process.HasExited -or $pending[0] -or $pending[1]) {
            if ([DateTime]::UtcNow -ge $deadline) { throw ('環境準備逾時：'+$script:stage) }
            Pulse
            for($i=0;$i -lt 2;$i++) {
                if ($pending[$i] -and $pending[$i].IsCompleted) {
                    $line=$pending[$i].GetAwaiter().GetResult()
                    if ($null -eq $line) { $pending[$i]=$null }
                    else {
                        [IO.File]::AppendAllText((Join-Path $stateDir 'setup.log'),$line+"`r`n",[Text.Encoding]::UTF8)
                        $pending[$i]=$readers[$i].ReadLineAsync()
                    }
                }
            }
            [Threading.Thread]::Sleep(40)
        }
        if ($process.ExitCode -ne 0) { throw ('環境準備未完成（'+$process.ExitCode+'），階段：'+$script:stage+'。請查看 .setup/setup.log。') }
    } finally {
        if (-not $process.HasExited) { $process.Kill(); $process.WaitForExit(5000) | Out-Null }
        $process.Dispose()
    }
}
function Download([string]$url,[string]$target,[string]$expected) {
    if (Test-Path -LiteralPath $target) {
        if ((Sha $target) -eq $expected) { return }
        throw ('下載快取雜湊不符，未執行：'+$target)
    }
    $part=$target+'.'+[Guid]::NewGuid().ToString('N').Substring(0,8)+'.part'
    [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12
    $client=New-Object Net.WebClient
    try {
        $job=$client.DownloadFileTaskAsync([uri]$url,$part)
        $deadline=[DateTime]::UtcNow.AddMinutes(10)
        while (-not $job.IsCompleted) {
            if ([DateTime]::UtcNow -ge $deadline) { throw '下載逾時，請確認網路後重試。' }
            Pulse; [Threading.Thread]::Sleep(100)
        }
        $job.GetAwaiter().GetResult() | Out-Null
        if ((Sha $part) -ne $expected) { throw '官方下載檔案雜湊不符；已停止，不會執行該檔案。' }
        [IO.File]::Move($part,$target)
    } finally {
        $client.CancelAsync(); $client.Dispose()
        if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
    }
}

try {
    if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') { throw 'Windows 限制目前腳本；請保留錯誤並核對應用程式控制，不要關閉防護。' }
    if (-not [Environment]::Is64BitProcess -or [Environment]::OSVersion.Version.Build -lt 22000) { throw '本發行版需使用 Windows 11 x64。' }
    if ($root.Length -gt 180 -or $root.StartsWith('\\') -or $root -match '[\r\n]') { throw '程式路徑過長或不是本機路徑，請完整解壓到較短的本機資料夾後重開。' }
    New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
    $env:PYTHONHOME=$null; $env:PYTHONPATH=$null; $env:VIRTUAL_ENV=$null
    $env:PYTHONIOENCODING='utf-8'
    $config=Get-Content -LiteralPath (Join-Path $root 'setup-inputs.json') -Raw | ConvertFrom-Json
    $pin=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'uv-provenance.json') -Raw | ConvertFrom-Json
    $lockHash=Sha (Join-Path $root 'uv.lock')
    $savedFile=Join-Path $stateDir 'state.json'
    if (-not $DataHome) { $DataHome=$env:BEXIT_HOME }
    if (-not $DataHome -and (Test-Path -LiteralPath $savedFile)) {
        try { $DataHome=(Get-Content -LiteralPath $savedFile -Raw | ConvertFrom-Json).home } catch { }
    }
    if (-not $DataHome) { $DataHome=Join-Path ([Environment]::GetFolderPath('UserProfile')) '.bexit' }
    $DataHome=[IO.Path]::GetFullPath($DataHome).TrimEnd('\')
    if (($DataHome.Length+15+170) -gt 240) {
        if ($NoUI -or $NoOpen) { throw '環境資料路徑過長，請用 -DataHome 指定較短的私人資料夾。' }
        Add-Type -AssemblyName System.Windows.Forms
        $folder=New-Object Windows.Forms.FolderBrowserDialog
        $folder.Description='請選擇較短的本機資料夾，存放工作台環境及帳本'
        try {
            if ($folder.ShowDialog() -ne 'OK') { throw '尚未選擇較短的環境資料夾。' }
            $DataHome=$folder.SelectedPath
        } finally { $folder.Dispose() }
    }
    if ($DataHome.StartsWith('\\') -or ($DataHome.Length+185) -gt 240 -or $DataHome -match '[\r\n]' -or
        $DataHome.StartsWith($env:SystemRoot,[StringComparison]::OrdinalIgnoreCase) -or $DataHome -eq [IO.Path]::GetPathRoot($DataHome)) { throw '請選擇較短、可寫入的本機私人資料夾。' }
    $sha=[Security.Cryptography.SHA256]::Create()
    try { $key=([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($root.ToLowerInvariant()+'|'+$lockHash)))).Replace('-','').Substring(0,12).ToLowerInvariant() }
    finally { $sha.Dispose() }
    foreach($dir in @('e','p','c','u','w','l','d','t')) { New-Item -ItemType Directory -Path (Join-Path $DataHome $dir) -Force | Out-Null }
    $environment=Join-Path $DataHome ('e\'+$key)
    $python=Join-Path $environment 'Scripts\python.exe'
    $pythonw=Join-Path $environment 'Scripts\pythonw.exe'
    $readyFile=Join-Path $environment 'bexit-ready.json'
    $browserPath=Join-Path $DataHome ('w\'+$config.webview2_version)
    $installed=$false
    Lock (Join-Path $DataHome ('l\'+$key+'.lock'))
    $ready=$null
    if (Test-Path -LiteralPath $readyFile) { try {$ready=Get-Content -LiteralPath $readyFile -Raw | ConvertFrom-Json} catch {} }
    $env:BEXIT_WEBVIEW2=$browserPath
    if (-not ($ready -and $ready.verified -and $ready.lock_sha256 -eq $lockHash -and
              (Test-Path -LiteralPath $pythonw) -and (Test-Path -LiteralPath (Join-Path $browserPath 'msedgewebview2.exe')))) {
        Progress '第一次準備需要網路。正在下載並驗證環境工具。'
        $script:stage='uv_download'
        $uvArchive=Join-Path $DataHome ('d\uv-'+$pin.version+'.zip')
        $uv=Join-Path $DataHome 'u\uv.exe'
        if (-not (Test-Path -LiteralPath $uv)) {
            Download $pin.archive_url $uvArchive $pin.archive_sha256
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $zip=[IO.Compression.ZipFile]::OpenRead($uvArchive)
            try {
                $entry=$zip.GetEntry('uv.exe')
                if (-not $entry) { throw '官方 uv 壓縮檔缺少 uv.exe。' }
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,$uv,$false)
            } finally { $zip.Dispose() }
        }
        $handle=[IO.File]::Open($uv,'Open','Read','Read'); $locks.Add($handle)
        $hash=[Security.Cryptography.SHA256]::Create()
        try { $actual=([BitConverter]::ToString($hash.ComputeHash($handle))).Replace('-','').ToLowerInvariant() } finally { $hash.Dispose() }
        if ($actual -ne $pin.executable_sha256) { throw 'uv 來源驗證失敗；未執行。請保留紀錄，不要關閉 Windows 防護。' }
        $env:UV_PYTHON_INSTALL_DIR=Join-Path $DataHome 'p'
        $env:UV_PROJECT_ENVIRONMENT=$environment
        $env:UV_CACHE_DIR=Join-Path $DataHome 'c'
        $env:UV_LINK_MODE='copy'
        $env:UV_PYTHON_DOWNLOADS='automatic'
        $script:stage='python_install'; Progress '正在準備專用 Python；不安裝到系統，也不修改 PATH 或登錄設定。'
        Child $uv @('python','install',[string]$config.python,'--no-bin','--no-registry','--no-config','--no-progress')
        $managed=Join-Path $DataHome ('p\cpython-'+$config.python+'-windows-x86_64-none\python.exe')
        if (-not (Test-Path -LiteralPath $managed)) { throw '指定的 Python 環境未完成。' }
        $env:UV_PYTHON_DOWNLOADS='never'
        $script:stage='packages'; Progress '正在安裝鎖定的環境套件；第一次通常需要數分鐘。'
        Child $uv @('sync','--project',$root,'--locked','--no-dev','--python',$managed,'--no-python-downloads','--no-config','--no-progress')
        [IO.File]::WriteAllText((Join-Path $environment 'Lib\site-packages\bexit-app.pth'),$root+"`n",(New-Object Text.UTF8Encoding($false)))
        $script:stage='webview'; Progress '正在準備原生桌面元件。'
        Lock (Join-Path $DataHome 'l\webview.lock')
        if (-not (Test-Path -LiteralPath (Join-Path $browserPath '.bexit-runtime.json'))) {
            $cab=Join-Path $DataHome ('d\webview2-'+$config.webview2_version+'.cab')
            Download $config.webview2_url $cab $config.webview2_sha256
            $extract=Join-Path $DataHome ('t\'+[Guid]::NewGuid().ToString('N').Substring(0,8))
            New-Item -ItemType Directory -Path $extract | Out-Null
            Child (Join-Path $env:SystemRoot 'System32\expand.exe') @($cab,'-F:*',$extract) 180
            $inner=Join-Path $extract ('Microsoft.WebView2.FixedVersionRuntime.'+$config.webview2_version+'.x64')
            if (-not (Test-Path -LiteralPath (Join-Path $inner 'msedgewebview2.exe'))) { throw '桌面元件解壓縮未完成。' }
            @{cabinet_sha256=$config.webview2_sha256} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $inner '.bexit-runtime.json') -Encoding utf8
            [IO.Directory]::Move($inner,$browserPath)
            [IO.Directory]::Delete($extract)
        }
        $script:stage='verify'; Progress '正在檢查環境、桌面及券商元件；不會登入或下單。'
        $probeFile=Join-Path $environment 'bexit-check.json'
        Child $python @('-I','-B','-X','utf8',(Join-Path $PSScriptRoot 'check_environment.py'),
            '--root',$root,'--environment',$environment,'--browser',$browserPath,'--out',$probeFile) 180
        [IO.File]::Move($probeFile,$readyFile)
        $installed=$true
    }
    if (-not $Runtime) {
        if (Test-Path -LiteralPath (Join-Path $root 'runtime')) { $Runtime=Join-Path $root 'runtime' }
        else { $Runtime=Join-Path $DataHome 'runtime' }
    }
    $Runtime=[IO.Path]::GetFullPath($Runtime)
    if ($Runtime.Length -gt 115) { throw '帳本路徑過長；請選擇較短的資料路徑，原帳本不會被搬移或清除。' }
    $status.stage='environment_ready'; $status.verified=$true; $status.installed=$installed
    $status.home=$DataHome; $status.environment=$environment; $status.runtime=$Runtime
    $status.browser=$browserPath; $status.lock_sha256=$lockHash
    $status | ConvertTo-Json | Set-Content -LiteralPath $savedFile -Encoding utf8
    if (-not $InstallOnly) {
        $arguments=@('-I','-B','-X','utf8',(Join-Path $root 'bootstrap.pyw'),'--runtime',$Runtime,'--port',[string]$Port)
        if ($NoOpen) { $arguments+='--no-open' }
        if ($Browser) { $arguments+='--browser' }
        $quoted=($arguments | ForEach-Object { Quote $_ }) -join ' '
        Start-Process -FilePath $pythonw -ArgumentList $quoted -WorkingDirectory $root -WindowStyle Hidden | Out-Null
    }
} catch {
    $failed=$true; $status.stage='failed_'+$script:stage; $status.error=$_.Exception.Message
    [Console]::Error.WriteLine($status.error)
    if (-not $NoUI -and -not $NoOpen) {
        try { Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.MessageBox]::Show($status.error,'環境準備未完成') | Out-Null } catch {}
    }
} finally {
    foreach($handle in $locks) { $handle.Dispose() }
    if ($script:form) { $script:form.Dispose() }
    if (Test-Path -LiteralPath $stateDir) { $status | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $stateDir 'status.json') -Encoding utf8 }
}
if ($failed) { exit 1 }
exit 0
