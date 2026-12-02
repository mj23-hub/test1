@echo off
chcp 65001 >nul
cd /d %~dp0
echo 必要なライブラリをインストールします...
where py >nul 2>&1 && (py -m pip install -r requirements.txt) || (python -m pip install -r requirements.txt)
echo.
echo 完了しました。start.bat をダブルクリックして起動してください。
pause
