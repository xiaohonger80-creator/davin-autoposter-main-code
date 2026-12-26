# Setup Guide

## 1. Prerequisites
- Windows 10/11
- Python 3.11+ on `PATH`
- `ffmpeg` and `ffprobe` on `PATH` (or copied into `./bin/`)
- Interactive Windows user session (Credential Manager + desktop toasts)

## 2. First Run
```powershell
Copy-Item .env.example .env
.\run.bat doctor
.\run.bat init-db
.\run.bat
```

## 3. Developer Console Setup

### YouTube (Google Cloud)
1. Create a project at `console.cloud.google.com`.
2. Enable **YouTube Data API v3**.
3. OAuth consent screen: **External**, add scopes `youtube.upload` and `youtube.readonly`, add your Google account as a **test user**.
4. Create Credentials -> **OAuth client ID** -> **Desktop app**.
5. Put `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET` into `.env`.
6. Run `.\run.bat auth youtube`.
7. Once testing works, change consent screen status from *Testing* to **In production** (otherwise refresh tokens expire every 7 days).

### Facebook Pages (Meta for Developers)
1. You need a **Facebook Page** (personal profiles are not supported).
2. Create an app at `developers.facebook.com`, add Facebook Login and Page permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts` (+ `pages_manage_engagement` for first comments).
3. Add redirect URI: `http://localhost:8765/oauth/facebook/callback`.
4. Set `META_APP_ID`, `META_APP_SECRET`, and `META_GRAPH_VERSION` (e.g. `v27.0`) in `.env`.
5. Run `.\run.bat auth facebook` while the app is in Development Mode (HTTP `localhost` is only allowed there).
6. Delete all test posts before switching the Meta app to **Live**. For later re-logins in Live mode, use **Accounts -> Import Facebook user token** in the dashboard.

### TikTok (TikTok for Developers)
1. Create a **Desktop** app at `developers.tiktok.com` with **Login Kit** and **Content Posting API**.
2. Register redirect URI: `http://127.0.0.1:8765/oauth/tiktok/callback`.
3. Request scopes `user.info.basic` and `video.upload` (draft inbox).
4. Set `TIKTOK_CLIENT_KEY` and `TIKTOK_CLIENT_SECRET` in `.env`.
5. Run `.\run.bat auth tiktok`.
6. Drafts appear in your TikTok app inbox; copy the caption from the dashboard/Telegram notification and publish on your phone.

## 4. Watch Folder (`khmer-animator-studio` Integration)
1. Write `<name>.mp4.part` into `inbox/`.
2. Rename to `<name>.mp4` once finished.
3. Write `<name>.json` last (via temp rename).
4. Autoposter waits for both files to settle (`WATCH_SETTLE_SECONDS`), validates, queues, and moves them to `inbox/done/` (or `inbox/rejected/` with `.error.txt`).

## 5. Optional Autostart (Ask First)
```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1
# To remove:
powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Uninstall
```

## 6. Go-Live Checklist
- All automated tests pass.
- 3 successful private/draft posts per platform (including 1 scheduled).
- Kill-and-restart tested once per platform with zero duplicates.
- Khmer title, description, and hashtags checked on a real phone.
- Google app set to **In production** (> 7 days without expiry).
- Meta test posts deleted, app switched to **Live**, public post verified logged out.
- Backup tested with `.\run.bat restore`.
- Set `SAFE_MODE_LOCK=false`, type `ENABLE PRODUCTION` in Settings, and publish **one** test post first.
