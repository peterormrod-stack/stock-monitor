@echo off
REM Removes the app and its icons. Your data in Documents\Stock Monitor is kept.
taskkill /IM "Stock Monitor.exe" /F >nul 2>nul
rmdir /s /q "%LOCALAPPDATA%\Programs\Stock Monitor" 2>nul
powershell -NoProfile -Command "$p=@([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('Startup')); foreach($d in $p){Remove-Item (Join-Path $d 'Stock Monitor.lnk') -ErrorAction SilentlyContinue}"
echo Stock Monitor removed. Your data is still in Documents\Stock Monitor.
pause
