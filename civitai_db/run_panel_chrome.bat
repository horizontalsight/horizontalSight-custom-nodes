@echo off
setlocal
rem civitai_db panel launcher - always open with Google Chrome
set "HERE=%~dp0"
set "PY=%HERE%..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%HERE%..\..\..\python_embeded\python.exe"
if not exist "%PY%" set "PY=%HERE%..\..\..\..\python\python.exe"
if not exist "%PY%" set "PY=%HERE%..\..\..\..\python_embeded\python.exe"
if not exist "%PY%" set "PY=%HERE%..\..\..\python\python.exe"
if not exist "%PY%" (
  echo [civitai_db] python.exe not found. Create .venv or install ComfyUI first.
  pause
  exit /b 1
)
"%PY%" "%HERE%devserver.py" --port 8099 --browser chrome %*
if errorlevel 1 pause
