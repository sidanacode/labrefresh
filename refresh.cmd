@echo off
rem Double-click to sign in if needed, refresh, then open a PowerShell window.
setlocal
cd /d "%~dp0"

rem ---- settings --------------------------------------------------------------
rem 1 = start Claude Code in the new PowerShell window, 0 = just open PowerShell.
set "START_CLAUDE=0"
rem Folder the new PowerShell window opens in.
set "WORK_DIR=%USERPROFILE%"
rem ---------------------------------------------------------------------------

if not exist ".venv\Scripts\python.exe" (
    echo labrefresh is not set up yet. From this folder, run:
    echo   powershell -ExecutionPolicy Bypass -File .\setup.ps1
    pause
    exit /b 1
)

".venv\Scripts\python.exe" refresh_lab.py --login %*
if errorlevel 1 (
    echo.
    echo Refresh FAILED - read the message above.
    pause
    exit /b 1
)

if "%START_CLAUDE%"=="1" (
    start "Claude Code" powershell -NoExit -Command "Set-Location -LiteralPath $env:WORK_DIR; claude"
) else (
    start "PowerShell" powershell -NoExit -Command "Set-Location -LiteralPath $env:WORK_DIR"
)
exit /b 0
