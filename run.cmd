@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "AGENT_PYTHON=..\.venv\Scripts\python.exe"
if not exist "%AGENT_PYTHON%" set "AGENT_PYTHON=.venv\Scripts\python.exe"
if not exist "%AGENT_PYTHON%" set "AGENT_PYTHON=python"
if "%~1"=="" (
  "%AGENT_PYTHON%" -m manju_agent doctor
  pause
) else (
  "%AGENT_PYTHON%" -m manju_agent %*
)
