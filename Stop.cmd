@echo off
call "%~dp0DustFlow.cmd" stop
if errorlevel 1 (
    pause
    exit /b 1
)
exit /b 0
