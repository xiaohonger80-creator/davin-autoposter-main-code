# Autoposter

Local-first, single-user video auto-poster for **YouTube**, **Facebook Pages**, and **TikTok**, built for Windows 10/11 with full Khmer Unicode support.

## Quick Start

1. Run `.\run.bat doctor` to verify Python 3.11+, `ffprobe`, local disk, hardware profile, Windows Credential Manager (`keyring`), `tzdata`, and UTF-8 output.
2. Copy `.env.example` to `.env` (keep `SAFE_MODE_LOCK=true` while testing; never commit `.env`).
3. Run `.\run.bat` (starts the local web dashboard at `http://127.0.0.1:8765/` and opens your browser).

## Common Commands

- `.\run.bat` — start dashboard, worker, and watch folder
- `.\run.bat doctor` — environment diagnostics
- `.\run.bat gen-key` — generate a 32+ char `API_KEY`
- `.\run.bat init-db` — initialize SQLite WAL database
- `.\run.bat probe FILE` — inspect video metadata & Short prediction
- `.\run.bat add FILE --meta FILE.json [--dry-run]` — validate and queue or dry-run
- `.\run.bat list` / `show ID` / `cancel ID` / `retry ID` / `confirm ID [--mark-published]`
- `.\run.bat resolve ID (--live URL | --repost | --skip)`
- `.\run.bat auth youtube|facebook|tiktok` — connect OAuth account
- `.\run.bat accounts` — list connected accounts
- `.\run.bat live-test youtube|facebook|tiktok FILE` — user-confirmed private/draft upload
- `.\run.bat backup [--out PATH]` / `.\run.bat restore BACKUP.db`

## Safety Defaults

- **Safe Mode is ON by default** (`SAFE_MODE_LOCK=true`). Public posting requires **both** `SAFE_MODE_LOCK=false` in `.env` **and** typing `ENABLE PRODUCTION` in Settings.
- **Official APIs only**; no stealth/anti-bot/CAPTCHA bypass code.
- **Never leaks secrets** to logs, events, or UI (`httpx`/`httpcore` quieted, redaction filter active, tokens & session URIs Fernet-encrypted with the key in Windows Credential Manager).
- **Never publishes twice**: commit-point state saved to SQLite before final upload/finish request.

## Documentation

- [docs/SETUP.md](docs/SETUP.md) — developer console setup & go-live checklist
- [docs/API_FACTS.md](docs/API_FACTS.md) — verified platform API facts (2026-12-26)
- [docs/RISKS.md](docs/RISKS.md) — platform limits, Windows caveats, and automation risks
- [01-architecture-and-plan.md](01-architecture-and-plan.md) — architecture & ADRs
