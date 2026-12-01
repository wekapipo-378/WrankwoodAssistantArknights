@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem Thin ASCII launcher for WAA v2 (WebUI + FastAPI).
rem Usage: start_waa.bat [--no-admin] [--no-browser] [--port 8765]

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Run: uv venv --python 3.12 .venv ^&^& uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m waa.cli %*
if errorlevel 1 (
    echo.
    pause
)
exit /b %errorlevel%
