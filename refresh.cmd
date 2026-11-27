@echo off
rem Double-click to refresh the lab key: signs in if needed (a browser window opens;
rem if you are still signed in it closes by itself), refreshes, then opens a fresh
rem PowerShell window and closes this one.
setlocal
cd /d "%~dp0"

rem ---- settings --------------------------------------------------------------
rem 1 = start Claude Code in the new PowerShell window, 0 = just open PowerShell.
set "START_CLAUDE=0"
rem Folder the new PowerShell window opens in.
set "WORK_DIR=%USERPROFILE%"
rem ---------------------------------------------------------------------------

where python >nul 2>nul && (set "PY=python") || (set "PY=py")
%PY% refresh_lab.py --login %*
if errorlevel 1 (
    echo.
    echo Refresh FAILED - read the message above.
    pause
    exit /b 1
)

rem WORK_DIR reaches the new window as an environment variable, so paths with
rem spaces or "&" need no extra quoting.
if "%START_CLAUDE%"=="1" (
    start "Claude Code" powershell -NoExit -Command "Set-Location -LiteralPath $env:WORK_DIR; claude"
) else (
    start "PowerShell" powershell -NoExit -Command "Set-Location -LiteralPath $env:WORK_DIR"
)
exit /b 0
