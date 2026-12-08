@echo off
rem Display PC installer for the exe version (no Python needed)
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_startup.ps1"
echo.
echo Done. Edit display.json (nas_root), then sign out / sign in to start.
echo This PC name is: %COMPUTERNAME%   (use it in Signage Admin to assign a channel)
pause
