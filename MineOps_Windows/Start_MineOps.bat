@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher not found. Install Python 3.12 for Windows with the Python launcher.
  pause
  exit /b 1
)
py -3.12 Start_MineOps.py %*
if errorlevel 1 (
  echo.
  echo MineOps stopped with an error. Check the message above and the logs folder.
  pause
)
