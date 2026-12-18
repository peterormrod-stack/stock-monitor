@echo off
REM Builds Stock Monitor.exe and installs it with Desktop and Start menu icons.
REM Your data (settings, spreadsheets, trades) is copied to Documents\Stock Monitor.
cd /d "%~dp0"
title Installing Stock Monitor
tasklist /FI "IMAGENAME eq Stock Monitor.exe" 2>nul | find /I "Stock Monitor.exe" >nul && (
  echo Stock Monitor is running. Please close it, then run this again.
  pause & exit /b 1
)
where python >nul 2>nul || (
  echo Python is needed once to build the app. Install it from https://www.python.org/downloads/
  echo ^(tick "Add python.exe to PATH"^), then run this again.
  pause & exit /b 1
)
if not exist .venv python -m venv .venv
call .venv\Scripts\activate.bat
echo.
echo [1/3] Installing the building blocks (first time takes a few minutes)...
python -m pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt pyinstaller || (echo Install failed. & pause & exit /b 1)
echo [2/3] Building Stock Monitor.exe...
pyinstaller --noconfirm --clean --onefile --windowed --name "Stock Monitor" --icon icon.ico ^
  --add-data "daytrader.yaml;." --add-data "defaults.yaml;." --add-data "icon.ico;." ^
  --hidden-import news --hidden-import journal --hidden-import settings_sync --hidden-import paths --hidden-import ai --hidden-import funds --hidden-import extras ^
  --collect-all curl_cffi --collect-data certifi --collect-data yfinance ^
  daytrader.py >build.log 2>&1 || (echo Build failed, see build.log in this folder. & pause & exit /b 1)
echo [3/3] Installing...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" || (pause & exit /b 1)
echo.
echo Done! Stock Monitor is on your Desktop and in the Start menu.
echo Your data folder: Documents\Stock Monitor
pause
