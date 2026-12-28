@echo off
setlocal
cd /d "%~dp0"
title UTT 4.0 - Local Workbench
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -I -B -X utf8 desktop.py
) else (
    python -I -B -X utf8 desktop.py
)
if errorlevel 1 pause
