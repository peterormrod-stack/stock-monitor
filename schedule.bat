@echo off
REM Runs the agent every weekday at the time below (24h, your local time).
REM 22:00 UK = after the US market closes. Change TIME if you like.
set TIME_TO_RUN=22:00
cd /d "%~dp0"
schtasks /Create /F /TN "StockAlertAgent" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST %TIME_TO_RUN% ^
  /TR "\"%~dp0.venv\Scripts\pythonw.exe\" \"%~dp0agent.py\""
echo Scheduled. To remove it later:  schtasks /Delete /TN "StockAlertAgent" /F
pause
