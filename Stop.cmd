@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" dustflow.py stop
) else (
    python dustflow.py stop
)
if errorlevel 1 pause
