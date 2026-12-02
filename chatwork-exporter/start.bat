@echo off
cd /d %~dp0
where pyw >nul 2>&1 && (start "" pyw chatwork_exporter.py) || (start "" pythonw chatwork_exporter.py)
