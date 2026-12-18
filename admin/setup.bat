@echo off
cd /d "%~dp0"
echo [1/4] Creating Python virtual environment...
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
echo [2/4] Installing packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
echo [3/4] Creating desktop shortcut for the admin tool...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $l=$ws.CreateShortcut([IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'Signage Admin.lnk')); $l.TargetPath='%~dp0.venv\Scripts\pythonw.exe'; $l.Arguments='\"%~dp0manager.py\"'; $l.WorkingDirectory='%~dp0'; $l.Save()"
echo [4/4] Registering the watcher task (starts at logon, updates on file changes)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0register_task.ps1"
echo.
echo Done. Open "Signage Admin" on the desktop.
pause
