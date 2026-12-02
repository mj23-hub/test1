@echo off
cd /d %~dp0
echo Checking required libraries...
python -m pip install -q -r requirements.txt
if errorlevel 1 (
  echo.
  echo [ERROR] Python not found or library install failed.
  pause
  exit /b 1
)
python app.py
pause
