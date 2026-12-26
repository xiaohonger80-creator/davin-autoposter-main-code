# Risks and Platform Caveats

## 1. YouTube Privacy Policy Reversal (2026-11-02)
Unverified Google Cloud apps are no longer forced to private-only uploads, and omitting `privacyStatus` now defaults to **public**. Autoposter always sends `privacyStatus` explicitly and enforces Safe Mode clamps.

## 2. TikTok Audit & Personal Upload Tools
TikTok's Content Sharing Guidelines exclude tools used solely for accounts managed by you or your team from public Direct Post audit approval. Do not expect an audit to unlock public Direct Post. Use **draft-to-inbox** (max 5 pending shares per 24 hours) and finish posts on your phone.

## 3. Facebook Page Visibility & App Mode
Facebook Pages support only **draft** or **published** (no private or unlisted). Development Mode posts are visible only to app roles; delete test posts before switching to Live mode or they become public immediately.

## 4. Windows Power & Locking Caveats
- Sleep stops scheduling and uploads. `SetThreadExecutionState` prevents idle sleep only while uploading — it cannot prevent lid-close sleep or shutdown.
- SQLite WAL **cannot** run on SMB/network shares; `DATA_DIR` must remain on a local disk.
- Run under your interactive Windows user account (never as `SYSTEM`), because Credential Manager and toast notifications require your user session.

## 5. Browser / Emulator Automation Warning
Browser automation (such as Playwright, optional Phase 4D) or mobile emulator automation (e.g., LDPlayer/ADB) may violate platform Terms of Service and can lead to account restrictions or bans. This project keeps official APIs as the primary path and includes **no** stealth, fingerprint-hiding, emulator-spoofing, CAPTCHA, or 2FA bypass code.

## 6. LAN Mode Exposure
Plain HTTP exposes `API_KEY` on the network. Never port-forward the dashboard to the internet; use only a trusted Private LAN or a VPN (e.g., Tailscale) with a 32+ character `API_KEY`.
