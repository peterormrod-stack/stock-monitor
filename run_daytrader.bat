@echo off
cd /d "%~dp0"
if not exist .venv ( echo Run setup.bat first. & pause & exit /b 1 )
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt
python daytrader.py
if errorlevel 1 pause
