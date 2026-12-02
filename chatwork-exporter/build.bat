@echo off
chcp 65001 >nul
cd /d %~dp0
echo ChatworkExporter.exe を作成します...
where py >nul 2>&1 && (set PY=py) || (set PY=python)
%PY% -m pip install -r requirements.txt pyinstaller
%PY% -m PyInstaller --noconfirm --onefile --windowed --name ChatworkExporter --collect-all playwright chatwork_exporter.py
echo.
echo dist\ChatworkExporter.exe ができました。
pause
