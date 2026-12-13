@echo off
set "DUSTFLOW_EXE=%~dp0runtime\llama-server.exe"
powershell.exe -NoProfile -Command "Get-Process -Name llama-server -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $env:DUSTFLOW_EXE } | Stop-Process"
