@echo off
rem Admin PC installer for the exe version (no Python needed)
cd /d "%~dp0"
echo [1/2] Creating desktop shortcut "Signage Admin"...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $l=$ws.CreateShortcut([IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'Signage Admin.lnk')); $l.TargetPath='%~dp0SignageAdmin.exe'; $l.WorkingDirectory='%~dp0'; $l.Save()"
echo [2/2] Registering the watcher task (starts at logon, updates on file changes)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0register_task.ps1"
echo.
echo Done. Edit settings.json (nas_root) or use the Settings tab in Signage Admin.
pause
