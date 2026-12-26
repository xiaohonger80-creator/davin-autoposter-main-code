param(
    [string]$AuthServerUrl = "https://auth.yourdomain.com"
)
$ErrorActionPreference = "Stop"

Write-Host "Checking PyInstaller..."
& .\.venv\Scripts\python.exe -m PyInstaller --version | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller is not installed. Run: .\.venv\Scripts\python.exe -m pip install pyinstaller"
}

Write-Host "Generating SHA-256 integrity manifest..."
& .\.venv\Scripts\python.exe -c "from pathlib import Path; from cloud_app.desktop_client.integrity import write_manifest; write_manifest(Path('cloud_app/desktop_client'))"
if ($LASTEXITCODE -ne 0) {
    throw "Failed to generate integrity manifest."
}

Write-Host "Building secret-free Desktop Client (excludes cloud_app.auth_server & .env)..."
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm cloud_app\desktop_client\build_exe.spec
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

$LauncherOut = "dist\DAVINAutoposterDesktop\START_DESKTOP.bat"
@"
@echo off
setlocal
set "DAVIN_AUTH_SERVER_URL=$AuthServerUrl"
set "DAVIN_LOCK_SERVER_URL=true"
start "" "http://127.0.0.1:8766"
"%~dp0DAVINAutoposterDesktop.exe"
"@ | Set-Content -Path $LauncherOut -Encoding ASCII

$ReadmeOut = "dist\DAVINAutoposterDesktop\START_HERE.txt"
@"
DAVIN Autoposter Desktop (Hybrid Client)
1. Double-click START_DESKTOP.bat (configured for $AuthServerUrl with server URL locked).
2. Or run DAVINAutoposterDesktop.exe directly.
3. Open http://127.0.0.1:8766 in Chrome.
4. Register/Login, connect YouTube, Facebook (auto-lists ALL personal & Business Pages), and TikTok.
NOTE: This package contains NO API client secrets.
"@ | Set-Content -Path $ReadmeOut -Encoding UTF8

Write-Host "Done! Output folder: dist\DAVINAutoposterDesktop"
