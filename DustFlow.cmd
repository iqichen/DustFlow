@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" dustflow.py
) else (
    python dustflow.py
)
if errorlevel 1 pause
