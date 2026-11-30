@echo off
chcp 65001 >nul
cd /d "%~dp0"
net session >nul 2>&1
if errorlevel 1 (
    echo [!] Run as administrator: right-click this file.
    pause
    exit /b 5
)
.venv\Scripts\python.exe tools\test_hold_time.py %*
echo.
pause
