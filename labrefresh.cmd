@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo labrefresh is not set up yet. From this folder, run:
    echo   powershell -ExecutionPolicy Bypass -File .\setup.ps1
    exit /b 1
)
".venv\Scripts\python.exe" refresh_lab.py %*
exit /b %ERRORLEVEL%
