@echo off
cd /d "%~dp0"
echo [1/3] Creating Python virtual environment...
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
echo [2/3] Installing packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install "PySide6>=6.6"
echo [3/3] Registering startup shortcut...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_startup.ps1"
echo.
echo Done. Edit display.json (nas_root), then sign out / sign in to start.
echo This PC name is: %COMPUTERNAME%   (use it in the admin tool to assign a channel)
pause
