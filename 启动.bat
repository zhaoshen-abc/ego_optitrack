@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY="
if exist "%~dp0runtime\python311\python.exe" set "PY=%~dp0runtime\python311\python.exe"
if not defined PY if defined PYTHON set "PY=%PYTHON%"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  for /f "delims=" %%i in ('powershell -NoProfile -Command "$p=(Get-ChildItem \"$env:USERPROFILE\Downloads\*\*\*\runtime\python311\python.exe\" -ErrorAction SilentlyContinue | Select-Object -First 1).FullName; if($p){$p}"') do set "PY=%%i"
)
if not defined PY (
  echo [ERROR] Python 3.9+ not found.
  pause
  exit /b 1
)

echo ============================================================
echo Ego Capture Service starting...
echo ============================================================
start "EgoCapture" /min "%PY%" -u -m app.server

set "READY="
for /L %%n in (1,1,30) do (
  if not defined READY (
    powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://127.0.0.1:8899/' -UseBasicParsing -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }" >nul 2>nul
    if !errorlevel! equ 0 (
      set "READY=1"
      echo Service ready after %%n seconds. Opening browser...
      start "" "http://127.0.0.1:8899/"
    ) else (
      echo Waiting... %%n / 30
      timeout /t 1 /nobreak >nul
    )
  )
)

if not defined READY (
  echo [WARN] Port 8899 not ready within 30s. Opening browser anyway...
  start "" "http://127.0.0.1:8899/"
)

echo.
echo Close this window to stop the service.
pause
