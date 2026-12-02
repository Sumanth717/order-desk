@echo off
title Order Desk - REHEARSAL (SAP not touched)
cd /d "%~dp0"
set DESK_SIMULATE=1

echo ==============================================================
echo   Order Desk - REHEARSAL (SAP not touched)
echo   Customer request ^> checked order ^> VA01 in SAP DE1 ^> VA03 check
echo ==============================================================
echo.
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3 from python.org and tick "Add Python to PATH".
  pause
  exit /b 1
)
for %%F in (o2c_desk.py desk.html o2c_smoketest.py o2c_config.json) do (
  if not exist "%~dp0%%F" (
    echo %%F is missing - keep all Order Desk files in one folder ^(C:\SAPAuto^).
    pause
    exit /b 1
  )
)
echo Stopping an Order Desk that is still running...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*o2c_desk.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
timeout /t 2 /nobreak >nul
echo The app opens in your browser at http://127.0.0.1:8770. Keep this window open while you use it.
echo.
python "%~dp0o2c_desk.py"
pause
