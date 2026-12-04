@echo off
rem Double-click start: the first run creates the environment, then Kora starts and the browser opens.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 run.py %*
) else (
    python run.py %*
)
if errorlevel 1 pause
