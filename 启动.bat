@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
if not exist "data\logs" mkdir "data\logs"
set "BOOT=data\logs\boot.log"
echo [%date% %time%] launcher start>> "%BOOT%"

rem ---------- force restart: kill existing service ----------
echo ============================================================
echo   [WARN] Force restart: any running service will be killed,
echo          and a recording in progress will be stopped.
echo ============================================================
echo [%date% %time%] force restart: stopping old service>> "%BOOT%"
powershell -NoProfile -Command "$p=@(); $p+=(Get-CimInstance Win32_Process -Filter 'Name=''python.exe''' | Where-Object { $_.CommandLine -like '*app.server*' } | Select-Object -ExpandProperty ProcessId); $p+=(Get-NetTCPConnection -LocalPort 8899 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess); $p=$p | Where-Object { $_ } | Sort-Object -Unique; foreach ($procId in $p) { try { Stop-Process -Id $procId -Force -ErrorAction Stop; Write-Output ('killed pid ' + $procId) } catch {} }" >> "%BOOT%" 2>&1

rem wait up to 10s for the port to be released
for /L %%n in (1,1,10) do (
  powershell -NoProfile -Command "try{(New-Object Net.Sockets.TcpClient).Connect('127.0.0.1',8899);exit 0}catch{exit 1}" >nul 2>nul
  if !errorlevel! neq 0 goto ports_free
  timeout /t 1 /nobreak >nul
)
echo [%date% %time%] WARN port 8899 still in use>> "%BOOT%"

:ports_free
echo [%date% %time%] old service stopped>> "%BOOT%"

rem ---------- pick a working python ----------
set "PY="
if exist "%~dp0python_path.txt" (
  set /p PY=<"%~dp0python_path.txt"
  echo [%date% %time%] python from python_path.txt>> "%BOOT%"
)
if not defined PY if exist "%~dp0runtime\python311\python.exe" set "PY=%~dp0runtime\python311\python.exe"
if not defined PY for /f "delims=" %%i in ('dir /s /b /a-d "%USERPROFILE%\Downloads\python.exe" 2^>nul ^| findstr /i /c:"\runtime\python311\python.exe"') do if not defined PY set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('py -3.11 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"
if not defined PY for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%i"

if not defined PY (
  echo [%date% %time%] ERROR no python found>> "%BOOT%"
  echo [ERROR] No usable Python 3.11 found.
  echo         Create python_path.txt in this folder with the full path to python.exe
  pause
  exit /b 1
)
echo [%date% %time%] python=%PY%>> "%BOOT%"

rem python 可执行性检查（杀进程后文件句柄释放需要时间，最多重试 3 次）
set "PY_OK=0"
for /L %%n in (1,1,3) do (
  "%PY%" -c "import sys" >nul 2>nul
  if !errorlevel! equ 1 (
    echo [%date% %time%] python check attempt %%n failed, retrying...>> "%BOOT%"
    timeout /t 1 /nobreak >nul
  ) else (
    set "PY_OK=1"
    goto py_ok
  )
)
:py_ok
if "!PY_OK!" neq "1" (
  echo [%date% %time%] ERROR python not executable after 3 retries: %PY%>> "%BOOT%"
  echo [ERROR] Python cannot run: %PY%
  pause
  exit /b 1
)
echo [%date% %time%] python executable ok>> "%BOOT%"

echo ============================================================
echo Ego Capture Service starting...
echo   Python: %PY%
echo ============================================================

start "EgoCapture" /min cmd /c ""%PY%" -u -m app.server > "data\logs\launcher.log" 2>&1"
echo [%date% %time%] service spawned>> "%BOOT%"

set "READY="
for /L %%n in (1,1,30) do (
  if not defined READY (
    powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://127.0.0.1:8899/' -UseBasicParsing -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }" >nul 2>nul
    if !errorlevel! equ 0 (
      set "READY=1"
      echo [%date% %time%] ready after %%n s>> "%BOOT%"
      echo Service ready after %%n seconds. Opening browser...
      start "" "http://127.0.0.1:8899/"
    ) else (
      echo Waiting... %%n / 30
      timeout /t 1 /nobreak >nul
    )
  )
)

if not defined READY (
  echo [%date% %time%] TIMEOUT, see launcher.log>> "%BOOT%"
  echo [WARN] Service not ready in 30s. Log:
  echo ------------------------------------------------------------
  if exist "data\logs\launcher.log" powershell -NoProfile -Command "Get-Content 'data\logs\launcher.log' -Tail 30"
  echo ------------------------------------------------------------
  pause
  exit /b 1
)

exit /b 0
