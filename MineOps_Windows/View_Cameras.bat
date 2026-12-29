@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
 echo Run Start_MineOps.bat once first.
 pause
 exit /b 1
)
".venv\Scripts\python.exe" View_Cameras.py
if errorlevel 1 pause
