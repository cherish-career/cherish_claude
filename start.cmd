@echo off
setlocal
set "PYTHONUTF8=1"
set "APP=%~dp0"
if not exist "%APP%.venv\Scripts\python.exe" (
    echo Run setup.cmd first.
    exit /b 1
)
"%APP%.venv\Scripts\python.exe" "%APP%main.py" %*
if errorlevel 1 (
    pause
    exit /b 1
)
