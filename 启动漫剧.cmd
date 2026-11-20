@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "APP_PYTHONW=%~dp0..\.venv\Scripts\pythonw.exe"
if not exist "%APP_PYTHONW%" set "APP_PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%APP_PYTHONW%" (
  echo Python environment not found. See README.md for setup.
  pause
  exit /b 1
)
set "APP_PYTHON=%APP_PYTHONW:pythonw.exe=python.exe%"
"%APP_PYTHON%" "%~dp0prepare_desktop_runtime.py"
if errorlevel 1 (
  echo Desktop runtime preparation failed. See data\gui.
  exit /b 1
)
call "%~dp0data\gui\stage-desktop-runtime.cmd"
if errorlevel 1 (
  echo Desktop runtime copy failed. See data\gui.
  exit /b 1
)
start "" /b "%APP_PYTHONW%" "%~dp0launch_gui.pyw"
exit /b 0
