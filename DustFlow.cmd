@echo off
setlocal
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if "%~1"=="" (
    "%PY%" "%~dp0dustflow.py" start
    if errorlevel 1 pause
    exit /b
)
"%PY%" "%~dp0dustflow.py" %*
exit /b %errorlevel%
