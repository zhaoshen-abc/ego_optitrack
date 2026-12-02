@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
set "EGO_ROOT=%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs" goto failed
set "BOOT=%~dp0data\logs\boot.log"
echo [%date% %time%] launcher start>>"%BOOT%"
echo ============================================================
echo [WARN] Force restart will stop the old service and recording.
echo ============================================================

rem Stop the old service, then wait for the port to be released.
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; try { $ids=@(Get-CimInstance Win32_Process -Filter 'Name=''python.exe''' | Where-Object { $_.CommandLine -like '*app.server*' } | Select-Object -ExpandProperty ProcessId); $ids+=@(Get-NetTCPConnection -LocalPort 8899 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess); foreach ($procId in ($ids | Where-Object { $_ -gt 0 } | Sort-Object -Unique)) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }; for ($i=0; $i -lt 10; $i++) { if (-not (Get-NetTCPConnection -LocalPort 8899 -State Listen -ErrorAction SilentlyContinue)) { exit 0 }; Start-Sleep -Seconds 1 }; throw 'Port 8899 is still in use.' } catch { Write-Output $_; exit 1 }" >>"%BOOT%" 2>&1
if errorlevel 1 goto failed

rem Read UTF-8 paths in PowerShell, not with SET /P.
rem stdout and stderr must use different log files.
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; try { $root=$env:EGO_ROOT; $candidates=@(); $pathFile=Join-Path $root 'python_path.txt'; if (Test-Path -LiteralPath $pathFile) { $p=(Get-Content -LiteralPath $pathFile -Raw -Encoding UTF8).Trim(); if ($p) { $candidates+=$p } }; $candidates+=(Join-Path $root 'runtime\python311\python.exe'); foreach ($name in @('py','python')) { if (Get-Command $name -ErrorAction SilentlyContinue) { if ($name -eq 'py') { $p=& py -3.11 -c 'import sys; print(sys.executable)' 2>$null } else { $p=& python -c 'import sys; print(sys.executable)' 2>$null }; if ($LASTEXITCODE -eq 0 -and $p) { $candidates+=([string]($p | Select-Object -Last 1)).Trim() } } }; $python=$null; foreach ($p in $candidates) { if (Test-Path -LiteralPath $p -PathType Leaf) { & $p -c 'import sys' *> $null; if ($LASTEXITCODE -eq 0) { $python=$p; break } } }; if (-not $python) { throw 'No usable Python found. Check python_path.txt or runtime\python311\python.exe.' }; Write-Output ('Python: '+$python); $proc=Start-Process -FilePath $python -ArgumentList '-u','-m','app.server' -WorkingDirectory $root -RedirectStandardOutput (Join-Path $root 'data\logs\launcher.log') -RedirectStandardError (Join-Path $root 'data\logs\launcher-error.log') -WindowStyle Minimized -PassThru; Write-Output ('Started PID: '+$proc.Id) } catch { Write-Output $_; exit 1 }" >>"%BOOT%" 2>&1
if errorlevel 1 goto failed

echo ============================================================
echo Ego Capture Service starting...
echo ============================================================
set /a ATTEMPT=0

:wait_ready
set /a ATTEMPT+=1
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://127.0.0.1:8899/' -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop | Out-Null; exit 0 } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 goto ready
echo Waiting... %ATTEMPT% / 30
if %ATTEMPT% geq 30 goto timed_out
timeout /t 1 /nobreak >nul
goto wait_ready

:ready
echo [%date% %time%] service ready>>"%BOOT%"
echo Service ready. Opening browser...
start "" "http://127.0.0.1:8899/"
exit /b 0

:timed_out
echo [ERROR] Service did not become ready after 30 checks.
goto show_logs

:failed
echo [ERROR] Launcher failed. Check the logs below.

:show_logs
powershell -NoProfile -Command "$root=$env:EGO_ROOT; foreach ($name in @('boot.log','launcher.log','launcher-error.log')) { $p=Join-Path $root ('data\logs\'+$name); if (Test-Path -LiteralPath $p) { Write-Output ('========== '+$name+' =========='); Get-Content -LiteralPath $p -Encoding UTF8 -Tail 30 } }"
pause
exit /b 1
