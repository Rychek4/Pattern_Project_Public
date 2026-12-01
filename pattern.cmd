@echo off
rem The `pattern` command: start, stop, status, doctor, setup, profile, autostart.
rem Run `pattern` with no arguments for help.
setlocal
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" (
    echo Pattern is not installed yet. Run install.cmd first.
    exit /b 1
)
"venv\Scripts\python.exe" -m installer %*
exit /b %ERRORLEVEL%
