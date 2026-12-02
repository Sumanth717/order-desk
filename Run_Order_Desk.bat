@echo off
title Order Desk - AI-assisted sales order intake for SAP DE1
cd /d "%~dp0"
set DESK_SIMULATE=
echo ==============================================================
echo   Order Desk - LIVE MODE (works in SAP DE1)
echo ==============================================================
echo.
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found.
  pause
  exit /b 1
)
if not exist "%~dp0o2c_smoketest.py" (
  echo o2c_smoketest.py is missing - keep all files in one folder.
  pause
  exit /b 1
)
echo Stopping any Order Desk that is still running (for example the rehearsal)...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*o2c_desk.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
timeout /t 2 /nobreak >nul
echo Close all SAP windows before you start an order.
echo Keep this window open while you use the app.
echo.
python "%~dp0o2c_desk.py" %*
echo.
pause
