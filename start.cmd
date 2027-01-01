@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
    echo First run requires Python 3.13 and an internet connection.
    python -m venv .venv
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import pydantic_ai, questionary, prompt_toolkit, rich, PIL, pathspec, regex" 2>nul
if errorlevel 1 (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" main.py
if not errorlevel 1 exit /b 0
:failed
echo Check Python 3.13, dependencies and model configuration in README.md.
pause
exit /b 1
