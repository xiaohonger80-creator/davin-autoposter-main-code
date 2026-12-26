# DAVIN Autoposter — Hybrid Multi-User Edition (`cloud_app/`)

> **Important:** The original single-user local tool (`autoposter/`) is **untouched** and continues to work as before.
> `cloud_app/` implements **Option 3 (Hybrid Architecture)**:
> - **`cloud_app/auth_server/`** — Deployed on a public HTTPS domain. Stores **all platform client secrets** securely server-side, handles Email/Password auth (`scrypt` + opaque hashed sessions), HTTPS OAuth callbacks for YouTube/Facebook/TikTok, **auto-lists ALL Facebook Pages (paginated)**, brokers short-lived tokens & TikTok `creator_info`, enforces daily upload quotas, and provides an **Admin Panel** (users, quotas, enable/disable, onboarding tracker, read-only Meta role sync, audit log).
> - **`cloud_app/desktop_client/`** — Distributable Windows client (`.exe` via PyInstaller). Contains **ZERO client secrets** and uploads videos **directly from the user's PC** (zero cloud video storage cost!).
> - **`cloud_app/review_kit/`** — Updated Privacy Policy, Terms, Data Deletion page, and step-by-step guides for **Google Verification**, **Meta App Review / Live Mode**, and **TikTok Production Audit**.

## Local Test (No Domain Needed Yet)
```powershell
# Terminal 1: Start Auth Server (dev ephemeral key)
.\.venv\Scripts\python.exe -m cloud_app.auth_server

# Terminal 2: Start Secret-Free Desktop Client
.\.venv\Scripts\python.exe -m cloud_app.desktop_client
```
- Auth Portal & Admin Panel: `http://127.0.0.1:8780` (first registered account becomes **Admin** when `ADMIN_BOOTSTRAP_EMAIL` is blank!)
- Desktop Client UI: `http://127.0.0.1:8766`

## Production Deployment (HTTPS Auth Server)
1. Copy `cloud_app/.env.server.example` → `cloud_app/.env.server` (never commit!).
2. Fill in `SERVER_PUBLIC_URL=https://auth.yourdomain.com`, `MASTER_ENCRYPTION_KEY`, and your YouTube/Meta/TikTok secrets.
3. Update `cloud_app/Caddyfile` with your real domain pointing to your VPS.
4. Start: `docker compose -f cloud_app/docker-compose.yml up -d --build`.
5. Follow `cloud_app/review_kit/META_APP_REVIEW_GUIDE.md`, `GOOGLE_VERIFICATION_GUIDE.md`, and `TIKTOK_AUDIT_GUIDE.md` so **any public user** can connect without developer-role restrictions!

## Build Windows `.exe` (Zero Secrets Inside)
```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\cloud_app\desktop_client\build_exe.ps1 -AuthServerUrl "https://auth.yourdomain.com"
```

## Security Guarantees
- `cloud_app/desktop_client/` **never** imports `cloud_app.auth_server` and **never** ships `CLIENT_SECRET`s.
- All OAuth tokens and Facebook Page tokens are encrypted at rest with Fernet.
- Refresh tokens never leave the Auth Server; rotated TikTok refresh tokens are saved atomically.
- Automated Meta Data Deletion Callback (`POST /api/meta/data-deletion`) verifies HMAC-SHA256 `signed_request`.
