@echo off
rem Called by Task Scheduler. Not the command people run by hand.
setlocal
cd /d "%~dp0"
if not exist debug mkdir debug
set "HOURS=%~1"
if "%HOURS%"=="" set "HOURS=3"
".venv\Scripts\python.exe" refresh_lab.py --if-older-than %HOURS% >> debug\refresh.log 2>&1
exit /b %ERRORLEVEL%
