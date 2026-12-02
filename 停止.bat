@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
if not exist "data\logs" mkdir "data\logs"
if not exist "data\logs" goto failed
set "STOP_LOG=%~dp0data\logs\stop.log"
echo ============================================================
echo [WARN] Stopping the service will interrupt any active recording.
echo ============================================================
echo [%date% %time%] stop requested>>"%STOP_LOG%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_previous_service.ps1" -Root "%CD%" >>"%STOP_LOG%" 2>&1
if errorlevel 1 goto failed
echo Ego Capture service stopped.
exit /b 0

:failed
echo [ERROR] Failed to stop the service. No other project's service will be stopped.
if exist "data\logs\stop.log" powershell -NoProfile -Command "Get-Content -LiteralPath 'data\logs\stop.log' -Tail 30"
pause
exit /b 1
