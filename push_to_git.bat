@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title DAVIN Autoposter - Safe Git Push Helper
cd /d "%~dp0"

REM --- Locate git.exe (works even when Git is not in PATH) ---
set "GIT_EXE="
where git >nul 2>&1
if not errorlevel 1 (
    set "GIT_EXE=git"
) else if exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" (
    set "GIT_EXE=%LOCALAPPDATA%\Programs\Git\cmd\git.exe"
) else if exist "C:\Program Files\Git\cmd\git.exe" (
    set "GIT_EXE=C:\Program Files\Git\cmd\git.exe"
) else if exist "C:\Program Files (x86)\Git\cmd\git.exe" (
    set "GIT_EXE=C:\Program Files (x86)\Git\cmd\git.exe"
)

if "%GIT_EXE%"=="" (
    echo [ERROR] git.exe not found! Install Git for Windows and try again.
    pause
    exit /b 1
)

echo ================================================================
echo   DAVIN Autoposter - Safe Git Push Helper
echo   Git: %GIT_EXE%
echo ================================================================
echo   [1] Push Legal Site  (pages\  -^> GitHub Pages)
echo   [2] Push Main Code   (DAVIN_Auto -^> GitHub repo)
echo   [3] Cancel
echo ================================================================
set "CHOICE="
set /p "CHOICE=Choose option (1/2/3): "

if "%CHOICE%"=="1" goto PUSH_PAGES
if "%CHOICE%"=="2" goto PUSH_MAIN
echo Cancelled.
pause
exit /b 0

:PUSH_PAGES
set "TARGET_DIR=%~dp0pages"
if not exist "%TARGET_DIR%\.git" (
    echo [ERROR] pages\.git not found.
    pause
    exit /b 1
)
goto DO_PUSH

:PUSH_MAIN
set "TARGET_DIR=%~dp0"
if not exist "%TARGET_DIR%\.git" (
    echo.
    echo [INFO] Main folder is not a git repo yet.
    set /p "DO_INIT=Initialize git repo here now? (Y/N): "
    if /i not "!DO_INIT!"=="Y" exit /b 0
    "%GIT_EXE%" init
    if errorlevel 1 (
        echo [ERROR] git init failed.
        pause
        exit /b 1
    )
    "%GIT_EXE%" branch -M main
    set /p "REPO_URL=Paste your GitHub repo URL (https://github.com/USER/REPO.git): "
    if "!REPO_URL!"=="" (
        echo [ERROR] No remote URL entered.
        pause
        exit /b 1
    )
    "%GIT_EXE%" remote add origin "!REPO_URL!"
)
goto DO_PUSH

:DO_PUSH
cd /d "%TARGET_DIR%"
echo.
echo --- Repository: %CD% ---
"%GIT_EXE%" remote -v
echo.
echo --- Changed files ---
"%GIT_EXE%" status -s
echo.

REM Check if remote exists
"%GIT_EXE%" remote get-url origin >nul 2>&1
if errorlevel 1 (
    set /p "REPO_URL=No 'origin' remote found. Paste GitHub URL: "
    if "!REPO_URL!"=="" (
        echo [ERROR] Remote URL required.
        pause
        exit /b 1
    )
    "%GIT_EXE%" remote add origin "!REPO_URL!"
)

set /p "DO_STAGE=Stage all safe changes with 'git add -A'? (Y/N): "
if /i not "!DO_STAGE!"=="Y" (
    echo Cancelled before staging.
    pause
    exit /b 0
)

"%GIT_EXE%" add -A

REM --- Secret Safety Check: abort immediately if any secret/runtime file is staged ---
set "BLOCKED="
for /f "delims=" %%F in ('"%GIT_EXE%" diff --cached --name-only') do (
    set "FILE=%%F"
    if /i "!FILE!"==".env" set "BLOCKED=!FILE!"
    if /i "!FILE!"==".env.server" set "BLOCKED=!FILE!"
    if /i not "!FILE:client_secret=!"=="!FILE!" set "BLOCKED=!FILE!"
    if /i not "!FILE:.db=!"=="!FILE!" set "BLOCKED=!FILE!"
    if /i not "!FILE:.pem=!"=="!FILE!" set "BLOCKED=!FILE!"
    if /i not "!FILE:.key=!"=="!FILE!" set "BLOCKED=!FILE!"
    if /i "!FILE:~0,5!"=="data/" set "BLOCKED=!FILE!"
    if /i "!FILE:~0,11!"=="data_cloud/" set "BLOCKED=!FILE!"
    if /i "!FILE:~0,13!"=="data_desktop/" set "BLOCKED=!FILE!"
    if /i "!FILE:~0,6!"=="inbox/" set "BLOCKED=!FILE!"
)

if defined BLOCKED (
    echo.
    echo [SECURITY BLOCK] Secret or runtime file detected in staging: !BLOCKED!
    echo Unstaging everything and aborting push. Check .gitignore first!
    "%GIT_EXE%" reset >nul 2>&1
    pause
    exit /b 2
)

echo.
echo --- Files staged to commit ---
"%GIT_EXE%" diff --cached --name-status
"%GIT_EXE%" diff --cached --quiet
if not errorlevel 1 (
    echo [INFO] Nothing new to commit. Checking push only...
    goto DO_GIT_PUSH
)

echo.
set "MSG="
set /p "MSG=Commit message (Enter for timestamped default): "
if "!MSG!"=="" (
    for /f "delims=" %%T in ('powershell -NoProfile -Command "Get-Date -Format ''yyyy-MM-dd HH:mm''"') do set "TS=%%T"
    set "MSG=Update DAVIN Autoposter (!TS!)"
)

"%GIT_EXE%" commit -m "!MSG!"
if errorlevel 1 (
    echo [ERROR] git commit failed.
    pause
    exit /b 1
)

:DO_GIT_PUSH
for /f "delims=" %%B in ('"%GIT_EXE%" branch --show-current') do set "BRANCH=%%B"
if "!BRANCH!"=="" set "BRANCH=main"
echo.
set /p "CONFIRM_PUSH=Push branch '!BRANCH!' to origin now? (Y/N): "
if /i not "!CONFIRM_PUSH!"=="Y" (
    echo Commit kept locally. Push skipped.
    pause
    exit /b 0
)

"%GIT_EXE%" push -u origin "!BRANCH!"
if errorlevel 1 (
    echo.
    echo [ERROR] git push failed. Check your GitHub login/remote permissions.
    pause
    exit /b 1
)

echo.
echo ================================================================
echo   [OK] Pushed '!BRANCH!' to origin successfully!
echo ================================================================
pause
exit /b 0
