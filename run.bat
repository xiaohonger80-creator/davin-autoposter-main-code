@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

cd /d "%~dp0"

set "PY_CMD="
where python >nul 2>&1
if not errorlevel 1 set "PY_CMD=python"
if not defined PY_CMD (
    where py >nul 2>&1
    if not errorlevel 1 set "PY_CMD=py -3"
)

if not exist ".venv\Scripts\python.exe" (
    if not defined PY_CMD (
        echo Python 3.11+ was not found on PATH. Install Python 3.11+ and retry.
        exit /b 1
    )
    echo Creating virtual environment...
    %PY_CMD% -m venv .venv
    if errorlevel 1 exit /b 1
)

set "VENV_PY=.venv\Scripts\python.exe"
set "STAMP=.venv\.deps_stamp"
set "NEED_INSTALL=0"
if not exist "%STAMP%" set "NEED_INSTALL=1"
if "%NEED_INSTALL%"=="0" (
    powershell -NoProfile -Command "if ((Get-Item 'pyproject.toml').LastWriteTimeUtc -gt (Get-Item '.venv\.deps_stamp').LastWriteTimeUtc) { exit 1 } else { exit 0 }" >nul 2>&1
    if errorlevel 1 set "NEED_INSTALL=1"
)

if "%NEED_INSTALL%"=="1" (
    echo Installing or updating dependencies...
    "%VENV_PY%" -m pip install -e .
    if errorlevel 1 exit /b 1
    echo ok> "%STAMP%"
)

if "%~1"=="" (
    "%VENV_PY%" -m autoposter serve --open-browser
) else (
    "%VENV_PY%" -m autoposter %*
)
exit /b %ERRORLEVEL%
