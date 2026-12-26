@echo off
rem Double-click this. First time it sets up, then it signs in and refreshes.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
    if errorlevel 1 (
        echo.
        echo Setup FAILED - read the message above.
        pause
        exit /b 1
    )
)
".venv\Scripts\python.exe" refresh_lab.py --login %*
if errorlevel 1 (
    echo.
    echo Refresh FAILED - read the message above.
    pause
    exit /b 1
)
echo.
echo Done. Restart Claude Code so it picks up the new key.
pause
exit /b 0
