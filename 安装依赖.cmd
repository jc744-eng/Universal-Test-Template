@echo off
setlocal
cd /d "%~dp0"
title UTT 4.0 - Install dependencies
python -I -B -X utf8 setup_workbench.py
if errorlevel 1 (
    echo Setup did not complete. Check Python, internet access and the errors above.
    pause
    exit /b 1
)
echo Done. Start the workbench using the other launcher.
pause
