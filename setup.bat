@echo off
REM One-time setup: creates a private Python environment and installs packages.
cd /d "%~dp0"
where python >nul 2>nul || (
  echo Python is not installed. Install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^) then run this again.
  pause & exit /b 1
)
python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
echo.
echo Setup done. Running a first test check...
python agent.py --test
pause
