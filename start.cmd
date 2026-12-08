@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "radar_version=3.13.17"
set "radar_hash=9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
set "radar_exe_hash=7c2fc2b303a4ee3cc14cc17b47bc6e8bca98c78792edd123b846a560da44b203"
set "radar_system=%SystemRoot%\System32"
set "radar_root=%~dp0"
set "radar_step=check Windows and the extracted files"
if not exist "%radar_root%tools\start_workbench.py" goto failed
if /i not "%PROCESSOR_ARCHITECTURE%"=="AMD64" if /i not "%PROCESSOR_ARCHITEW6432%"=="AMD64" goto failed
if not defined EXIT_RADAR_HOME set "EXIT_RADAR_HOME=%LOCALAPPDATA%\KGIExitRadar"
for %%I in ("%EXIT_RADAR_HOME%") do set "EXIT_RADAR_HOME=%%~fI"
set "radar_store=%EXIT_RADAR_HOME%\python"
set "radar_step=create the application data folder"
if not exist "%radar_store%\" mkdir "%radar_store%"
if not exist "%radar_store%\" goto failed
set "radar_log=%EXIT_RADAR_HOME%\setup.log"
echo Checking Intraday Exit Radar environment...
for /d %%D in ("%radar_store%\%radar_version%-*") do (
    call :check_python "%%~fD"
    if not errorlevel 1 goto ready
)

set "radar_generation=%radar_version%-%RANDOM%-%RANDOM%"
set "radar_stage=%radar_store%\stage-%radar_generation%"
set "radar_step=create an isolated setup folder"
mkdir "%radar_stage%\runtime" 2>nul || goto failed
set "radar_zip=%radar_stage%\python.zip"
echo [1/3] Downloading Python %radar_version% from python.org...
set "radar_step=download Python from python.org"
"%radar_system%\curl.exe" --disable --fail --silent --show-error --proto "=https" --connect-timeout 12 --max-time 90 --output "%radar_zip%" "https://www.python.org/ftp/python/%radar_version%/python-%radar_version%-embed-amd64.zip" >> "%radar_log%" 2>&1 || goto failed
echo [2/3] Verifying and extracting Python...
set "radar_step=verify the Python download SHA-256"
call :check_hash "%radar_zip%" "%radar_hash%" || goto failed
set "radar_step=extract Python"
"%radar_system%\tar.exe" -xf "%radar_zip%" -C "%radar_stage%\runtime" >> "%radar_log%" 2>&1 || goto failed
echo [3/3] Checking the private runtime...
set "radar_step=check the private Python runtime"
call :check_python "%radar_stage%\runtime" || goto failed
set "radar_step=publish the verified Python runtime"
move "%radar_stage%\runtime" "%radar_store%\%radar_generation%" >> "%radar_log%" 2>&1 || goto failed
set "radar_python=%radar_store%\%radar_generation%\python.exe"
del /q "%radar_zip%" 2>nul
rmdir "%radar_stage%" 2>nul
>> "%radar_log%" echo Private Python %radar_version% prepared successfully.

:ready
echo Python %radar_version% ready.
if /i "%~1"=="--prepare-only" exit /b 0
set "radar_step=start the workbench"
"%radar_python%" -I -B -X utf8 "%radar_root%tools\start_workbench.py" %*
if errorlevel 1 goto failed
exit /b 0

:check_python
if not exist "%~1\python.exe" exit /b 1
call :check_hash "%~1\python.exe" "%radar_exe_hash%" || exit /b 1
"%~1\python.exe" -I -B -c "import sqlite3, ssl, sys; assert '.'.join(map(str,sys.version_info[:3])) == '%radar_version%'" >> "%radar_log%" 2>&1 || exit /b 1
set "radar_python=%~1\python.exe"
exit /b 0

:check_hash
"%radar_system%\certutil.exe" -hashfile "%~1" SHA256 | "%radar_system%\findstr.exe" /i /x /c:"%~2" >nul
exit /b %errorlevel%

:failed
if defined radar_log >> "%radar_log%" echo Start failed: %radar_step%.
echo.
echo Intraday Exit Radar could not %radar_step%.
if defined radar_log echo Setup log: "%radar_log%"
echo Extract all files first. For a failed download, check the network and run start.cmd again.
echo If Windows blocked a file, see the Windows startup section in README.md.
if /i "%~1"=="" pause
exit /b 1
