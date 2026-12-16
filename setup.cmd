@echo off
setlocal
set "PYTHONUTF8=1"
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
   python -m venv .venv
   if errorlevel 1 goto :failed
)
".venv\Scripts\python.exe" -m pip install -e ".[test]"
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto :failed
popd
exit /b 0

:failed
popd
exit /b 1
