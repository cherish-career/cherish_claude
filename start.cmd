@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Run setup.cmd first.
    exit /b 1
)
"%PYTHON%" "%~dp0main.py" %*
exit /b %ERRORLEVEL%
