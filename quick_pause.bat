@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo quick-pause: go back to squad screen, then click start.
.venv\Scripts\python.exe tools\quick_pause.py %*
echo.
pause
