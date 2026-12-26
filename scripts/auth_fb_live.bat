@echo off
title DAVIN Autoposter - Live Facebook Re-login (Cloudflare HTTPS Tunnel)
cd /d "%~dp0\.."

where cloudflared >nul 2>&1
if errorlevel 1 (
  if exist "C:\Program Files (x86)\cloudflared\cloudflared.exe" (
    set "CF=C:\Program Files (x86)\cloudflared\cloudflared.exe"
  ) else (
    echo [ERROR] cloudflared.exe not found. Install Cloudflare Tunnel first.
    pause
    exit /b 1
  )
) else (
  set "CF=cloudflared"
)

echo ====================================================================
echo  Temporary FREE HTTPS tunnel for Facebook OAuth (Meta Live Mode)
echo  1. Copy the https://*.trycloudflare.com URL printed below
echo  2. In Meta App Dashboard -> Facebook Login -> Valid OAuth Redirect URIs,
echo     add:  https://YOUR-TUNNEL.trycloudflare.com/oauth/facebook/callback
echo  3. Set META_REDIRECT_HOST=YOUR-TUNNEL.trycloudflare.com in .env temporarily
echo     (or pass it when connecting), then close this window when done!
echo  Note: Existing Page tokens do NOT expire, so you only need this when
echo        adding a brand new Facebook account or refreshing revoked access.
echo ====================================================================
echo.
"%CF%" tunnel --url http://127.0.0.1:8765
pause
