@echo off
rem Build Python-free executables. Run once on any Windows PC that has Python 3.10+.
rem Output: build\release\SignageAdmin and build\release\SignageDisplay
cd /d "%~dp0.."
if not exist "build\.venv\Scripts\python.exe" (
  py -3 -m venv build\.venv 2>nul || python -m venv build\.venv
)
"build\.venv\Scripts\python.exe" -m pip install --upgrade pip
"build\.venv\Scripts\python.exe" -m pip install -r admin\requirements.txt pyinstaller
"build\.venv\Scripts\python.exe" build\build_release.py
if errorlevel 1 (
  echo BUILD FAILED
) else (
  echo.
  echo Copy build\release\SignageAdmin   to the admin PC
  echo Copy build\release\SignageDisplay to each display PC
)
pause
