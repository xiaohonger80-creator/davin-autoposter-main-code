# CLAUDE.md — Local Video Auto-Poster

## Current Phase
- **Phases 0, 1, 2, 3, and 4A: COMPLETE (verified with ruff, mypy, pytest).**
- **Connected & live-tested (Safe Mode ON):** YouTube (`In production`), 6 Facebook Pages (Graph `v27.0`, Development Mode), TikTok Sandbox (`DAVIN-Test`). Legal pages hosted on GitHub Pages and verified for TikTok.
- **Dashboard additions:** `FB Pages (1/page)` batch composer (`POST /api/posts/batch-facebook`, per-Page video/title/caption/hashtags in `post_targets.options_json`) and `Work processing` pipeline view (filter summary cards, 5-step stepper, progress bar, expandable target event timeline, `?v=3` cache-busting, `no-store` header on `/`).
- **Not run / waiting for user approval:** `scripts/install_task.ps1`, switching Meta app to Live / disabling Safe Mode, and optional Phases `4B` (LAN ingest), `4C` (PyInstaller exe), `4D` (Playwright fallback).
- Reference docs: `01-architecture-and-plan.md`, `02-master-build-prompt.md`, `docs/API_FACTS.md`, `docs/SETUP.md`, `docs/RISKS.md`.

## Commands (PowerShell / Windows)
- `.\run.bat` — creates/updates `.venv` (via `.deps_stamp`), starts dashboard + worker + watch folder, opens browser
- `.\run.bat doctor | init-db | gen-key | accounts | serve | run-worker [--once]`
- `.\run.bat probe FILE | add FILE --meta FILE.json [--dry-run] | list | show ID | cancel ID`
- `.\run.bat auth youtube|facebook|tiktok | retry ID | confirm ID [--mark-published] | resolve ID --live URL|--repost|--skip`
- `.\run.bat live-test youtube|facebook|tiktok FILE | backup [--out PATH] | restore BACKUP.db`
- Lint / Typecheck / Test:
  - `.venv\Scripts\ruff.exe check .`
  - `.venv\Scripts\mypy.exe autoposter`
  - `.venv\Scripts\pytest.exe -q`

## Architecture & Key Decisions
- Python 3.11+ (dev: 3.13.14), SQLite 3.50.4 WAL (local disk only; `GetDriveTypeW` + UNC check).
- Single process (`serve`): FastAPI lifespan runs `Worker` + `InboxWatcher` + SSE `EventHub`.
- Adapters (`autoposter/uploaders/youtube.py`, `facebook.py`, `tiktok.py`) never import DB or FastAPI; wired via `uploaders/registry.py` and `UploadContext` hooks.
- Commit-point state (`commit_state='sent'`) is committed to SQLite before every final chunk/finish request; boot recovery reconciles before claiming.
- Fernet tokens & upload session URIs stored encrypted in SQLite; key lives only in OS keyring (`WinVaultKeyring`).
- TikTok Desktop PKCE uses lowercase **hex** SHA-256; rotated refresh tokens saved atomically before use; drafts carry no caption (`paused_user_action` / `tiktok_finish_in_app`).
- Facebook Reels checks `bytes_transfered` then `bytes_transferred`; `META_GRAPH_VERSION` required (latest checked: `v27.0`).
- YouTube always sends `privacyStatus`, `selfDeclaredMadeForKids`, `containsSyntheticMedia` (2026-11-02 policy reversal: omitted defaults to public). Description limit is **5,000 UTF-8 bytes**.
- Dashboard (`autoposter/web/static/`): plain local HTML/CSS/JS, zero CDNs, zero `.innerHTML`, Khmer font stack (`Noto Sans Khmer`, `Khmer OS Battambang`, `Leelawadee UI`), `line-height: 1.85` & `letter-spacing: 0` on `[lang="km"]`.
- `run.bat` is pure ASCII, CRLF, sets `PYTHONUTF8=1` and `chcp 65001`.

## Known Notes
- Live tests, OAuth connections, Task Scheduler install, and visual browser screenshot review in Khmer await user confirmation.
