@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0.."

start "DAVIN Auth Server (8780)" cmd /k ".venv\Scripts\python.exe -m cloud_app.auth_server"
timeout /t 2 /nobreak >nul
start "DAVIN Desktop Client (8766)" cmd /k ".venv\Scripts\python.exe -m cloud_app.desktop_client"
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8780"
start "" "http://127.0.0.1:8766"
