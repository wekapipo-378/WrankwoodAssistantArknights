@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [WAA] Python venv not found: .venv\Scripts\python.exe
    echo [WAA] This folder is a fresh clone. Run these two lines once, then retry:
    echo [WAA]   py -3.13 -m venv .venv
    echo [WAA]   .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

".venv\Scripts\python.exe" "tools\axis_console.py" %*
rem exit code 2 = another console is already running and was brought to front.
rem Only that exact code skips the prompt; crashes still show the traceback.
if "%ERRORLEVEL%"=="2" exit /b 0
pause
