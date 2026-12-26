# Auto-Poster: Architecture, Setup and Build Plan

Local, single-user video posting for YouTube, Facebook Pages and TikTok.
Platform facts were checked against the official docs on **2026-12-26**; [sources](#sources) are at the end. The build prompt (deliverable 5) is in [02-master-build-prompt.md](02-master-build-prompt.md).

## Read this first: where reality differs from the brief

| # | The brief assumed | What the docs say now | Design decision |
|---|---|---|---|
| 1 | Unverified YouTube apps can only post private videos | Reversed on **2 Nov 2026**. API uploads are no longer forced private, and a request that omits privacy defaults to **public** | The platform no longer protects you from mistakes. The app always sends `privacyStatus` explicitly, and Safe Mode enforces private |
| 2 | TikTok direct posting becomes public after an audit | TikTok's guidelines list a tool for uploading to accounts "you or your team manages" as **not acceptable** for audit | Plan on **draft to inbox** permanently. You finish each post in the TikTok app |
| 3 | A caption is sent with every post | The TikTok draft endpoint has **no caption field** | The job pauses with a **Copy caption** button, and the caption is included in the notification |
| 4 | `chunk_size_mb = 4` on low-spec PCs | TikTok requires chunks of at least **5 MB** (files under 5 MB go whole) | Keep 4 as the profile value. Each adapter clamps it. RAM is unaffected because files are read in 1 MiB buffers |
| 5 | Private/unlisted testing on every platform | Facebook Pages have no private or unlisted option: **draft or public** only | Explicit privacy mapping table (section 1.4) |
| 6 | Development Mode is enough for your own Facebook Page | Development Mode posts are visible **only to people with a role on the app** | Test in Development, then switch the app to Live. Old test posts become visible at that moment, so delete them first |
| 7 | One status list | A finished upload that is waiting for you in TikTok is not "published", and an uncertain result is not "failed" | Added `needs_review`, plus a `pause_reason` on `paused_user_action` |

---

## 1. System architecture and ADRs

### 1.1 Diagram

```
  Web UI (127.0.0.1)     CLI        Watch folder       POST /api/jobs/ingest
        │                 │        inbox/*.mp4+json     (optional, API key)
        └────────┬────────┴───────────────┬────────────────────┘
                 ▼                        ▼
        ┌──────────────────────────────────────────┐
        │ Core service: validate, de-duplicate,    │
        │ apply Safe Mode, create post + N targets │
        └────────────────────┬─────────────────────┘
                             ▼
        ┌──────────────────────────────────────────┐
        │ SQLite (WAL): posts, targets, events,    │◄── encrypted tokens
        │ sessions, inbox memory, usage            │    (key in OS keyring)
        └────────────────────┬─────────────────────┘
                             ▼
        ┌──────────────────────────────────────────┐
        │ Worker (asyncio, same process)           │◄── hardware profile
        │ recovery → poll → lease → upload → retry │    low/balanced/high
        └──────┬──────────────┬──────────────┬─────┘
               ▼              ▼              ▼
          YouTube        Facebook         TikTok      [Playwright, off]
               └──────────────┼──────────────┘
                              ▼
           Events → log file, UI, Windows toast, Telegram
```

One Python process runs the web server, scheduler and worker. The CLI writes to the same database. Only the process holding the engine lock uploads.

### 1.2 Decisions (ADRs)

| ADR | Decision | Why | Cost accepted |
|---|---|---|---|
| 1 | **SQLite WAL**, not Postgres/Redis | One user, one file, no service to run | One writer at a time, so keep transactions short. WAL does **not** work on network shares: the DB must be on a local disk |
| 2 | **asyncio DB poller**, not APScheduler | The DB already holds the schedule. A second job store can disagree with it after a crash | Up to `POLL_SECONDS` late |
| 3 | **`httpx` for all three platforms**, no vendor SDKs | Same retry, streaming, logging and mocking everywhere; small footprint | You write about one small resumable-upload loop per platform |
| 4 | **Stream from disk** in 1 MiB buffers | Memory use does not depend on video size or chunk size | None significant |
| 5 | **Official APIs first**; Playwright off | Stable, permitted, light on RAM | Some features are missing (TikTok drafts need your phone) |
| 6 | **FastAPI + plain HTML/JS**, not a desktop GUI | Low RAM, good Khmer text rendering in the browser, works over LAN later | You open a browser tab |
| 7 | **Missed schedule → ask you** | A PC that slept for two days must not publish a burst of stale posts | You must click once |
| 8 | **Fernet-encrypted tokens in SQLite, key in keyring** | Windows Credential Manager entries have a small size limit, and long OAuth tokens can exceed it. One short key always fits | A DB backup restored on another PC needs a re-login. That is a safety feature |
| 9 | **App schedules by default**; YouTube `publishAt` is opt-in | One consistent behaviour on all platforms. `publishAt` is better if the PC is often off, because the video is already uploaded | With `publishAt`, a time in the past publishes immediately, so the app must check it just before sending |
| 10 | **Folder polling**, not `watchdog` | File events are unreliable on SMB shares; polling a small folder is cheap | A few seconds' delay |

### 1.3 Windows caveats

- **Sleep stops everything.** During an active upload the app calls `SetThreadExecutionState` to prevent idle sleep, then releases it. It cannot prevent lid-close sleep or shutdown.
- **For scheduled posts, the PC must be awake.** Either disable sleep on the posting machine or have Task Scheduler wake it (`WakeToRun`; wake timers must be allowed in the power plan).
- **Start at user log-on, not as a SYSTEM service.** The keyring belongs to your Windows user, and toasts need your desktop session.
- **Windows has no timezone database.** `zoneinfo` needs the `tzdata` package.
- **Defender or a sync client can lock a new file.** Treat `PermissionError` in the watch folder as "still settling".

### 1.4 Privacy mapping and Safe Mode

| Requested | YouTube | Facebook Page | TikTok draft | TikTok direct |
|---|---|---|---|---|
| `draft` | private | draft | inbox | not allowed |
| `private` | private | draft | inbox | `SELF_ONLY` |
| `unlisted` | unlisted | draft + warning | inbox | not allowed |
| `public` | public | published | inbox | chosen by you in the UI |

**Safe Mode is on for new installs.** It changes YouTube `public` to `private`, Facebook to draft, and TikTok to inbox. The value really sent is stored in `effective_privacy` and shown in the UI, so a downgraded post is never a surprise. Public posting needs both `SAFE_MODE_LOCK=false` and the UI production toggle.

### 1.5 Job states

```
draft → queued → validating → uploading → processing → published
          ▲          │            │           │
          │          └────────────┴───────────┴──► failed        (permanent error)
          ├── retry with backoff (transient error, nothing committed)
          ├── you confirm ◄── paused_user_action  (missed time, re-login, finish in TikTok)
          └── you decide  ◄── needs_review        (it may already be live)
   any waiting state ──► skipped
```

A waiting retry is `queued` with `next_retry_at` set. The TikTok inbox case moves from `paused_user_action` to `published` once status polling reports that you posted it.

### 1.6 Duplicate prevention: the commit point

Every upload has one request after which the post may exist. **Before** it, retry freely. **After** it, ask the platform first.

| Platform | Commit request | If the reply is lost |
|---|---|---|
| YouTube | Final chunk `PUT` | Send an empty `PUT` with `Content-Range: bytes */TOTAL`. A finished upload returns the original result; `308` means continue. If the session has expired (`404`) → `needs_review` |
| Facebook Reel | `upload_phase=finish` | `GET /{video_id}?fields=status`. Look at `publishing_phase` |
| Facebook video | `POST /{page_id}/videos` | No ID was received, so → `needs_review`. The UI lists recent Page videos to compare |
| TikTok | Final chunk `PUT` | `publish_id` was saved at init, so call the status endpoint |

The rule in code: set `commit_state='sent'` and commit it to the DB **before** sending that request, and `confirmed` after the reply. On boot:

- `none` + a saved session → ask the platform for the offset and resume.
- `none` + no session → re-queue.
- `sent` → reconcile as above. Never re-upload automatically.

### 1.7 Errors and retries

| Class | Examples | Action |
|---|---|---|
| Transient | timeout, connection reset, 5xx, 429 | Backoff with full jitter: `random(0, min(cap, base × 2^n))`. Honour `Retry-After` |
| Quota | YouTube `quotaExceeded`, TikTok daily caps, the Facebook reel limit | Wait until the platform's reset, without using up retries. Notify |
| Auth | expired or revoked token | Refresh once; then pause as `reauth`. Pause that account's other jobs too |
| Permanent | bad format, too long, missing permission | `failed`, with a plain-language fix |
| Ambiguous | reply lost after commit | Reconcile, else `needs_review` |

---

## 2. Repository layout and schemas

### 2.1 Folder tree

```
autoposter/
├─ run.bat                     # create venv, install, start server
├─ pyproject.toml              # deps + ruff + mypy + pytest config
├─ .env.example   .gitignore   README.md   CLAUDE.md
├─ autoposter/
│  ├─ __main__.py              # python -m autoposter <command>
│  ├─ cli.py                   # argparse commands
│  ├─ config.py                # pydantic-settings, validation, redaction
│  ├─ hardware.py              # psutil detection -> Profile
│  ├─ paths.py                 # data dirs, frozen-exe aware, ASCII temp names
│  ├─ logging_setup.py         # rotating JSON logs + redaction filter
│  ├─ i18n.py                  # t("key") from locales/*.json
│  ├─ db/
│  │  ├─ schema.sql   migrations/
│  │  ├─ connection.py         # pragmas, short transactions, backup
│  │  └─ repo.py               # every SQL statement lives here
│  ├─ core/
│  │  ├─ models.py             # Pydantic v2: PostIn, TargetIn, Sidecar, enums
│  │  ├─ states.py             # allowed status transitions
│  │  ├─ service.py            # create/confirm/cancel/retry; used by UI, CLI, watch, ingest
│  │  ├─ worker.py             # poller, lease, concurrency, retries
│  │  ├─ recovery.py           # boot-time reconcile
│  │  ├─ schedule.py           # UTC conversion, missed policy
│  │  ├─ retry.py              # error classes, backoff + jitter
│  │  └─ safety.py             # safe mode, privacy mapping
│  ├─ media/
│  │  ├─ probe.py              # ffprobe JSON -> MediaInfo
│  │  ├─ rules.py              # per-platform validation -> errors/warnings
│  │  ├─ transcode.py          # remux / hwaccel with CPU fallback
│  │  └─ stream.py             # chunk planning, async file-range reader
│  ├─ auth/
│  │  ├─ token_store.py        # Fernet + keyring
│  │  └─ oauth.py              # state, PKCE, callback handling
│  ├─ uploaders/
│  │  ├─ base.py               # BaseUploader + result types
│  │  ├─ registry.py
│  │  ├─ youtube.py   facebook.py   tiktok.py
│  │  └─ playwright_fallback.py
│  ├─ inbox/watcher.py
│  ├─ notify/                  # base.py console.py toast.py telegram.py
│  ├─ web/
│  │  ├─ app.py                # FastAPI factory, lifespan starts the worker
│  │  ├─ security.py           # Host/Origin checks, API key
│  │  ├─ routes_*.py           # pages, jobs, oauth, ingest, logs
│  │  └─ static/               # index.html app.js style.css
│  └─ locales/                 # en.json km.json
├─ tests/                      # unit/ integration/ fixtures/ conftest.py
├─ docs/                       # SETUP.md RISKS.md API_FACTS.md
├─ scripts/                    # install_task.ps1 build_exe.ps1
├─ inbox/                      # git-ignored: drop files; done/ and rejected/ inside
├─ bin/                        # git-ignored: optional ffmpeg.exe, ffprobe.exe
└─ data/                       # git-ignored: app.db logs/ backups/ diagnostics/
```

Runtime dependencies: `fastapi`, `uvicorn`, `httpx`, `pydantic`, `pydantic-settings`, `psutil`, `keyring`, `cryptography`, `python-multipart`, `tzdata`. A Windows toast package is optional, as is `playwright`. ffmpeg/ffprobe are separate programs.

### 2.2 SQLite DDL

This DDL was executed on SQLite 3.50, and the constraints and the claim query were tested.

```sql
-- Connection pragmas (run on EVERY new connection, not only at creation):
--   PRAGMA journal_mode = WAL;  PRAGMA synchronous = NORMAL;
--   PRAGMA foreign_keys = ON;   PRAGMA busy_timeout = 5000;
-- All timestamps are UTC text in exactly this form: 2026-12-26T03:15:00Z
-- (fixed width, so string comparison equals time comparison).

CREATE TABLE schema_version (
  version    INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

CREATE TABLE app_settings (          -- runtime toggles changed from the UI
  key        TEXT PRIMARY KEY,       -- production_mode, missed_policy, ui_lang...
  value_json TEXT NOT NULL CHECK (json_valid(value_json)),
  updated_at TEXT NOT NULL
);

CREATE TABLE accounts (              -- one channel, Page or TikTok user
  id            INTEGER PRIMARY KEY,
  platform      TEXT NOT NULL CHECK (platform IN ('youtube','facebook','tiktok')),
  external_id   TEXT NOT NULL,       -- channel id / page_id / open_id
  display_name  TEXT NOT NULL,
  is_default    INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0,1)),
  status        TEXT NOT NULL DEFAULT 'connected'
                CHECK (status IN ('connected','token_expiring','reauth_required','disabled')),
  created_at    TEXT NOT NULL,
  UNIQUE (platform, external_id)
);
CREATE UNIQUE INDEX ux_accounts_default ON accounts(platform) WHERE is_default = 1;

CREATE TABLE oauth_tokens (          -- Fernet ciphertext; key lives in the OS keyring
  account_id         INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  kind               TEXT NOT NULL CHECK (kind IN ('user','page')),
  access_token_enc   BLOB NOT NULL,
  refresh_token_enc  BLOB,
  scopes             TEXT NOT NULL DEFAULT '',
  access_expires_at  TEXT,           -- from the API response; NULL = none reported
  refresh_expires_at TEXT,
  updated_at         TEXT NOT NULL,
  PRIMARY KEY (account_id, kind)
);

CREATE TABLE posts (                 -- the master post
  id              TEXT PRIMARY KEY,  -- uuid4
  idempotency_key TEXT NOT NULL UNIQUE,
  source          TEXT NOT NULL CHECK (source IN ('ui','cli','watch','ingest')),
  video_path      TEXT NOT NULL,
  video_sha256    TEXT NOT NULL CHECK (length(video_sha256) = 64),
  video_size      INTEGER NOT NULL CHECK (video_size > 0),
  thumbnail_path  TEXT,
  title           TEXT NOT NULL,
  description     TEXT NOT NULL DEFAULT '',
  hashtags_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hashtags_json)),
  privacy         TEXT NOT NULL DEFAULT 'private'
                  CHECK (privacy IN ('draft','private','unlisted','public')),
  ai_generated    INTEGER NOT NULL DEFAULT 0 CHECK (ai_generated IN (0,1)),
  probe_json      TEXT CHECK (probe_json IS NULL OR json_valid(probe_json)),
  scheduled_at    TEXT,              -- NULL = as soon as possible
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX ix_posts_schedule ON posts(scheduled_at);
CREATE INDEX ix_posts_hash     ON posts(video_sha256);   -- "same video already posted?"

CREATE TABLE post_targets (          -- one job per post per account
  id                TEXT PRIMARY KEY,
  post_id           TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  account_id        INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
  platform          TEXT NOT NULL CHECK (platform IN ('youtube','facebook','tiktok')),
  adapter           TEXT NOT NULL DEFAULT 'official' CHECK (adapter IN ('official','playwright')),
  options_json      TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(options_json)),
  dry_run           INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0,1)),
  effective_privacy TEXT,            -- what was really sent after safe-mode clamping
  status            TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
                    ('draft','queued','validating','uploading','processing','published',
                     'paused_user_action','needs_review','failed','skipped')),
  pause_reason      TEXT,            -- missed_schedule, tiktok_finish_in_app, reauth...
  -- crash recovery
  commit_state      TEXT NOT NULL DEFAULT 'none' CHECK (commit_state IN ('none','sent','confirmed')),
  session_uri_enc   BLOB,            -- encrypted: an upload URL is itself a credential
  session_ref       TEXT,            -- FB video_id / TikTok publish_id
  session_expires_at TEXT,
  bytes_sent        INTEGER NOT NULL DEFAULT 0 CHECK (bytes_sent >= 0),
  -- result
  platform_post_id  TEXT,
  platform_url      TEXT,
  published_at      TEXT,
  -- retry
  retry_count       INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
  next_retry_at     TEXT,
  last_error_code   TEXT,
  last_error        TEXT,            -- redacted, human readable
  -- worker lease
  lease_owner       TEXT,
  lease_expires_at  TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE (post_id, account_id),
  CHECK (status <> 'published' OR published_at IS NOT NULL),
  CHECK (status <> 'paused_user_action' OR pause_reason IS NOT NULL)
);
CREATE INDEX ix_targets_claim ON post_targets(status, next_retry_at);
CREATE INDEX ix_targets_post  ON post_targets(post_id);
CREATE UNIQUE INDEX ux_targets_remote
  ON post_targets(platform, platform_post_id) WHERE platform_post_id IS NOT NULL;

CREATE TABLE target_events (         -- append-only history shown in the UI
  id          INTEGER PRIMARY KEY,
  target_id   TEXT NOT NULL REFERENCES post_targets(id) ON DELETE CASCADE,
  at          TEXT NOT NULL,
  from_status TEXT,
  to_status   TEXT,
  message     TEXT NOT NULL,
  data_json   TEXT CHECK (data_json IS NULL OR json_valid(data_json))
);
CREATE INDEX ix_events_target ON target_events(target_id, id);

CREATE TABLE api_usage (             -- LOCAL estimate; the platform stays the authority
  platform   TEXT NOT NULL,
  account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
  bucket     TEXT NOT NULL,          -- e.g. youtube.upload, facebook.reel_publish
  at         TEXT NOT NULL,
  amount     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX ix_usage ON api_usage(platform, bucket, at);

CREATE TABLE inbox_files (           -- watch-folder memory, survives restarts
  path        TEXT PRIMARY KEY,
  size        INTEGER NOT NULL,
  mtime_ns    INTEGER NOT NULL,
  state       TEXT NOT NULL CHECK (state IN ('settling','enqueued','rejected')),
  post_id     TEXT REFERENCES posts(id) ON DELETE SET NULL,
  error       TEXT,
  first_seen  TEXT NOT NULL,
  last_change TEXT NOT NULL
);
```

**Atomic job claim.** Run it inside `BEGIN IMMEDIATE`. The worker calls it only while it has a free slot, and it permits one active upload per platform:

```sql
UPDATE post_targets
SET status = 'validating', lease_owner = :worker, lease_expires_at = :lease_until,
    updated_at = :now
WHERE id = (
  SELECT t.id FROM post_targets t JOIN posts p ON p.id = t.post_id
  WHERE t.status = 'queued'
    AND (p.scheduled_at  IS NULL OR p.scheduled_at  <= :now)
    AND (t.next_retry_at IS NULL OR t.next_retry_at <= :now)
    AND NOT EXISTS (            -- at most one active upload per platform
      SELECT 1 FROM post_targets a
      WHERE a.platform = t.platform AND a.status IN ('validating','uploading'))
  ORDER BY COALESCE(p.scheduled_at, p.created_at), t.id
  LIMIT 1)
RETURNING *;
```

Before claiming, a separate step moves *missed* jobs (later than `MISSED_GRACE_MINUTES`) to the configured policy, so a stale job can never be claimed by accident.

### 2.3 Watch-folder sidecar

`<name>.mp4` + `<name>.json`, both UTF-8. A leading BOM is tolerated.

```json
{
  "schema_version": 1,
  "title": "រឿងនិទានខ្មែរ ភាគ ១ 🌾",
  "description": "ដំណើររឿងខ្លីសម្រាប់គ្រួសារ",
  "hashtags": ["ខ្មែរ", "animation"],
  "privacy": "private",
  "ai_generated": true,
  "scheduled_at": "2027-01-05T19:00:00+07:00",
  "thumbnail": "រឿង ភាគ ១.jpg",
  "targets": {
    "youtube": { "made_for_kids": false, "tags": ["khmer", "animation"] },
    "facebook": { "mode": "reel", "first_comment": "អរគុណសម្រាប់ការទស្សនា ❤️" },
    "tiktok": { "mode": "draft", "caption": "ភាគ ១ 🌾 #ខ្មែរ" }
  }
}
```

<details><summary>Full JSON Schema</summary>

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "Watch-folder sidecar v1",
  "type": "object",
  "additionalProperties": false,
  "required": ["schema_version", "title", "targets"],
  "properties": {
    "schema_version": { "const": 1 },
    "idempotency_key": { "type": "string", "minLength": 8, "maxLength": 128,
      "description": "Optional. Default: hash of video + targets. Reusing a key never creates a second post." },
    "title": { "type": "string", "minLength": 1 },
    "description": { "type": "string", "default": "" },
    "hashtags": { "type": "array", "items": { "type": "string", "pattern": "^[^\\s#]+$" }, "default": [],
      "description": "Without the # sign" },
    "privacy": { "enum": ["draft", "private", "unlisted", "public"], "default": "private" },
    "ai_generated": { "type": "boolean", "default": false,
      "description": "Sets each platform's AI/synthetic-media disclosure" },
    "scheduled_at": { "type": ["string", "null"], "format": "date-time", "default": null,
      "description": "ISO 8601 WITH offset, e.g. 2027-01-05T19:00:00+07:00" },
    "thumbnail": { "type": ["string", "null"], "default": null,
      "description": "File name in the same folder; no path separators" },
    "targets": {
      "type": "object", "minProperties": 1, "additionalProperties": false,
      "properties": {
        "youtube": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "account": { "type": "string", "description": "Channel id; default account if omitted" },
            "title": { "type": "string", "maxLength": 100 },
            "description": { "type": "string" },
            "privacy": { "enum": ["private", "unlisted", "public"] },
            "tags": { "type": "array", "items": { "type": "string" } },
            "category_id": { "type": "string", "default": "22" },
            "made_for_kids": { "type": "boolean" },
            "native_schedule": { "type": "boolean", "default": false }
          },
          "required": ["made_for_kids"]
        },
        "facebook": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "account": { "type": "string", "description": "page_id" },
            "mode": { "enum": ["reel", "video"], "default": "reel" },
            "description": { "type": "string" },
            "privacy": { "enum": ["draft", "public"] },
            "first_comment": { "type": "string" }
          }
        },
        "tiktok": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "account": { "type": "string", "description": "open_id" },
            "mode": { "enum": ["draft", "direct"], "default": "draft" },
            "caption": { "type": "string" }
          }
        }
      }
    }
  }
}
```

</details>

**Producer rules.** Write the video as `name.mp4.part` and rename it when finished. Write the `.json` **last**, also through a rename. The JSON is the "ready" signal. The app additionally waits until both files are unchanged for `WATCH_SETTLE_SECONDS`.

**After enqueue** the pair moves to `inbox/done/`; invalid pairs go to `inbox/rejected/` with a `.error.txt`. A `scheduled_at` without a UTC offset is rejected rather than guessed.

`made_for_kids` is required for YouTube because it is a legal declaration. The app must not guess it, particularly for animated stories.

### 2.4 `.env.example`

```ini
# Copy to .env. Never commit .env. Save as UTF-8.

# --- App ---
# DB, logs, backups. Must be a LOCAL disk, never a network share
DATA_DIR=data
# Watch folder. May be an SMB share
INBOX_DIR=inbox
# Display only; the DB always stores UTC
DISPLAY_TZ=Asia/Phnom_Penh
# en | km
UI_LANG=en
LOG_LEVEL=INFO

# --- Safety ---
# true = nothing can go public, even if the UI toggle says production
SAFE_MODE_LOCK=true
# true = validate and log the plan, send no upload
DRY_RUN=false

# --- Web server ---
# Any other value requires API_KEY, or startup fails
WEB_HOST=127.0.0.1
# Must match the redirect URIs in the developer consoles
WEB_PORT=8765
# 32+ random chars; create with: python -m autoposter gen-key
API_KEY=
# Accepted Host headers (blocks DNS rebinding); add the LAN IP/name for LAN mode
ALLOWED_HOSTS=127.0.0.1,localhost

# --- Performance ---
# auto | low | balanced | high
PROFILE=auto
# Blank = from profile
MAX_CONCURRENT_UPLOADS=
# Blank = from profile; adapters clamp it to platform rules
CHUNK_SIZE_MB=
# Blank = from profile; probe_only | remux | auto_hwaccel
FFMPEG_MODE=
# Blank = search PATH, then ./bin
FFPROBE_PATH=
FFMPEG_PATH=
# Pause ingest and transcode below this
MIN_FREE_DISK_MB=2048

# --- Scheduler ---
POLL_SECONDS=5
# Later than this = "missed"
MISSED_GRACE_MINUTES=15
# skip | post_with_delay_stagger | require_manual_confirm
MISSED_POLICY=require_manual_confirm
MISSED_STAGGER_MINUTES=20
MAX_RETRIES=6
# Size and mtime must be unchanged this long
WATCH_SETTLE_SECONDS=10

# --- YouTube (Google Cloud, "Desktop app" OAuth client) ---
YOUTUBE_CLIENT_ID=
YOUTUBE_CLIENT_SECRET=
# Copy from YOUR project's Quotas page; blank = no local limit
YOUTUBE_DAILY_UPLOAD_SOFT_LIMIT=

# --- Facebook ---
META_APP_ID=
META_APP_SECRET=
# Required for Facebook, e.g. the current vNN.0 in Meta's changelog
META_GRAPH_VERSION=
# Meta's development-mode HTTP exception names "localhost"
META_REDIRECT_HOST=localhost
# Copy from the current Reels guide; blank = let the API decide
FB_REEL_MIN_SECONDS=
FB_REEL_MAX_SECONDS=

# --- TikTok ---
TIKTOK_CLIENT_KEY=
TIKTOK_CLIENT_SECRET=
# Unaudited apps can only direct-post privately
TIKTOK_DIRECT_POST_ENABLED=false

# --- Notifications ---
NOTIFY_DESKTOP=true
# Blank = off
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

# --- Optional fallback (off by default; read docs/RISKS.md first) ---
PLAYWRIGHT_ENABLED=false
PLAYWRIGHT_PROFILE_DIR=data/browser-profile
```

### 2.5 Hardware profiles

| Setting | low | balanced | high |
|---|---|---|---|
| Auto-selected when | RAM ≤ 8 GB **or** ≤ 4 cores | everything else | RAM ≥ 16 GB **and** ≥ 8 cores |
| `max_concurrent_uploads` | 1 | 2 | 3 (one per platform) |
| `chunk_size_mb` | 4 | 8 | 32 |
| `ffmpeg_mode` | `probe_only` | `remux` only if needed | `auto_hwaccel` |
| If you force a transcode | 2 threads, below-normal priority | half the cores | hardware encoder, CPU fallback |
| `browser_concurrency` | 1 | 1 | 1 |
| Read buffer | 1 MiB | 1 MiB | 1 MiB |

```python
def classify(ram_gib: float, cores: int) -> str:
    """cores = psutil.cpu_count(logical=False) or psutil.cpu_count() or 1"""
    # Firmware/iGPU reserve RAM: an "8 GB" PC reports ~7.7, a "16 GB" PC ~15.7.
    if ram_gib <= 8.5 or cores <= 4:
        return "low"
    if ram_gib >= 15.0 and cores >= 8:
        return "high"
    return "balanced"
```

- **Order of precedence:** explicit value in `.env` → chosen profile → auto-detection.
- **Hardware encoders:** being listed by `ffmpeg -encoders` does not prove one works. Encode one second of test video with each of `h264_nvenc`, `h264_qsv` and `h264_amf`, cache the first that succeeds, and fall back to `libx264`.
- **Low disk space** is a guard, not a profile input: below `MIN_FREE_DISK_MB`, pause ingest and transcoding.

### 2.6 Chunk planning

```python
MIB = 1024 * 1024

def plan_youtube(size: int, want_mib: int) -> list[tuple[int, int]]:
    """Half-open (start, end) ranges. Every chunk but the last is a multiple of 256 KiB."""
    step = max(1, want_mib) * MIB                      # any whole MiB is a multiple of 256 KiB
    return [(s, min(s + step, size)) for s in range(0, size, step)]

def plan_tiktok(size: int, want_mib: int) -> tuple[int, int, list[tuple[int, int]]]:
    """Return (chunk_size, total_chunk_count, ranges). The last chunk absorbs the remainder."""
    step = min(max(want_mib, 6), 64) * 1_000_000       # 6..64 MB is safe under MB or MiB
    if size <= step:                                   # small file: one whole chunk
        return size, 1, [(0, size)]
    count = size // step                               # floor, NOT ceil
    ranges = [(i * step, (i + 1) * step) for i in range(count)]
    ranges[-1] = (ranges[-1][0], size)
    return step, count, ranges
```

TikTok's count is **floor**, and the last chunk absorbs the remainder. Using `ceil` is the classic bug here. Facebook Reels take one streamed request from a byte `offset`, not separate chunks.

### 2.7 Two-machine setup

| | A: shared folder | B: HTTP ingest |
|---|---|---|
| How | Render PC writes to `\\POSTER\inbox` | Render PC calls `POST /api/jobs/ingest` |
| Setup | Easiest | Set `WEB_HOST`, `ALLOWED_HOSTS`, `API_KEY`, and a firewall rule limited to the Private network |
| Good for | Home LAN, large files | Scripts that need an immediate answer |
| Watch out | Follow the `.part` rename rule | Plain HTTP exposes the key on the network: use a trusted LAN or a VPN such as Tailscale, and never port-forward it |

**Start with A.** In both cases the database, tokens and logins stay on the posting machine. Never put `data/` on the share.

**Connecting `khmer-animator-studio`:** when a render finishes, have it write `name.mp4.part` into `inbox/`, rename it to `name.mp4`, then write `name.json`. It needs no other link to this app. I have not seen that project's code, so its export hook still has to be written there.

---

## 3. Developer console setup

Console labels change often. Follow the intent if a button has a different name. Register each redirect URI **exactly** as written, including the trailing path.

| Platform | Redirect URI |
|---|---|
| YouTube | `http://127.0.0.1:8765/oauth/youtube/callback` (Desktop clients need no registration) |
| Facebook | `http://localhost:8765/oauth/facebook/callback` |
| TikTok | `http://127.0.0.1:8765/oauth/tiktok/callback` |

### 3.1 YouTube (Google Cloud)

- [ ] Create a project at console.cloud.google.com.
- [ ] APIs & Services → Library → enable **YouTube Data API v3**.
- [ ] Configure the OAuth consent screen: user type **External**, with your own email as contact.
- [ ] Add scopes `youtube.upload` and `youtube.readonly`. The second is needed to read your channel name and check processing status.
- [ ] Add your Google account as a **test user**.
- [ ] Create credentials → OAuth client ID → **Desktop app**. Copy the ID and secret to `.env`.
- [ ] Connect, then upload one short private video.
- [ ] Once that works, change the publishing status from *Testing* to **In production**.

**Gotchas**
- In *Testing*, refresh tokens **expire after 7 days**, so the app would ask you to log in every week. *In production* without verification shows an "unverified app" warning that you click through for your own account.
- `videos.insert` now has its **own daily quota bucket**, separate from the general pool that thumbnails use. Read your real numbers on the project's Quotas page.
- Custom thumbnails need a channel with that feature enabled. For Shorts, set one only after processing has succeeded.
- `made_for_kids` is always sent explicitly, as is `containsSyntheticMedia` for AI-made video.
- Whether a video counts as a Short is YouTube's decision, based on shape and length. The API has no "Short" flag, so the app only predicts it.

### 3.2 Facebook Page (Meta for Developers)

- [ ] You need a Facebook **Page** on which you have full control. **Personal profiles are not supported** by the API.
- [ ] Create an app at developers.facebook.com. Choose the use case for managing Pages, and add Facebook Login.
- [ ] Copy the App ID and App Secret to `.env`. Set `META_GRAPH_VERSION` to the newest version in Meta's changelog.
- [ ] Add the redirect URI under *Valid OAuth Redirect URIs*.
- [ ] Permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`; plus `pages_manage_engagement` if you use first comments.
- [ ] Connect, choose the Page, and upload one **draft** reel.
- [ ] Before real posting: **delete the test posts**, then switch the app to **Live**. Meta will ask for a privacy policy URL.

**App Review:** apps used only by people with a role on the app need **Standard Access**, which is granted automatically. Review (Advanced Access) is for apps serving other people. Meta's docs do not spell this out for Pages specifically, so confirm it with one real public post viewed from a logged-out browser.

**Gotchas**
- **Local login:** Meta allows HTTP `localhost` redirects only while the app is in Development Mode; `127.0.0.1` is not documented. Connect *before* switching to Live. For later re-logins, the app has an **Import token** screen that accepts a token from Meta's Graph API Explorer.
- **Tokens:** the app exchanges the login for a long-lived user token (about 60 days in Meta's example), then gets the Page token. Long-lived Page tokens have no fixed expiry but can be invalidated, for example by a password change. The regular-video upload also needs the *user* token, so the app warns before that one expires.
- **Reels:** the current guide lists 9:16, 3–90 seconds and a limit of 30 API posts per rolling 24 hours. Facebook announced in 2025 that all videos would become reels, but the API still documents both flows. Check the live guide when building.

### 3.3 TikTok (TikTok for Developers)

- [ ] Create an app at developers.tiktok.com, platform **Desktop**.
- [ ] Add **Login Kit** and the **Content Posting API**.
- [ ] Register the redirect URI. A port is required and must match.
- [ ] Scopes: `user.info.basic` and `video.upload` (drafts). Add `video.publish` only for direct posting, with *Direct Post* switched on.
- [ ] Copy the client key and secret to `.env`.
- [ ] Connect, upload one draft, then open the notification in the TikTok app to finish it.

**Gotchas**
- **Unaudited direct posts** are limited to `SELF_ONLY`, and the TikTok account must itself be **private** when posting. Combined with row 2 at the top, drafts are the practical route to public TikTok posts.
- You can have at most **5 unfinished drafts per 24 hours**. The app counts them and waits.
- **PKCE differs from the standard:** TikTok desktop wants the SHA-256 challenge as **hex**, not base64url.
- Every refresh returns a **new refresh token** and cancels the old one. The app must save it before using the access token.
- The upload URL lasts **one hour**. If a slow connection cannot finish in time, the app starts a new upload; nothing was posted yet, so this is safe.
- Sandbox exists, but its page does not say whether private Content Posting works there. Expect to test with a real account.
- Direct Post has UI rules: no preselected privacy, interaction options off, commercial-content disclosure, and a consent line. A JSON file cannot give that consent, so direct-post jobs from the watch folder stop for confirmation in the UI.

---

## 4. Phased build plan

| Phase | Build | You can move on when |
|---|---|---|
| **0 Foundation** | Skeleton, config, hardware profile, DB, models, ffprobe checks, CLI | `doctor` passes; a Khmer-named file is probed and queued; dry run prints the exact plan |
| **1 YouTube** | Token store, OAuth, worker, resumable upload, thumbnail | A private video uploads; killing the app at about 50% and restarting resumes it with **one** video on the channel |
| **2 Facebook + TikTok** | Both adapters, retries, commit-point recovery, missed schedules | A draft reel appears on the Page; a draft arrives in TikTok; every lost-reply test creates no duplicate |
| **3 Dashboard** | Web UI, schedule view, Khmer form, live log, watch folder, notifications | You can do a full week of posting without the CLI |
| **4 Windows polish** | `run.bat`, autostart, backup; optional exe, LAN ingest, Playwright interface | It survives a reboot and works on a second PC |

**After Phase 1 the app is already useful.** Use it for real YouTube posts before building further. In Phase 4, build only the optional parts you need.

---

## 5. Master Build Prompt

See [02-master-build-prompt.md](02-master-build-prompt.md).

---

## 6. Testing and acceptance

### 6.1 Automated tests (no real network calls)

| Area | Test | Pass condition |
|---|---|---|
| Memory | Stream a 2 GB sparse file to a local fake server, using `low` and `high` | Process RSS rises by less than 60 MB, and by about the same in both |
| Khmer | `រឿង ភាគ ១ 🌾.mp4` in a Khmer folder with spaces | Probe, enqueue, upload, DB, log and UI all show it unchanged |
| Khmer | Title over YouTube's 100-character limit | Rejected with a clear message; **never** cut, because cutting can split a Khmer cluster |
| Khmer | Same filename in any HTTP header | An ASCII-safe name is sent instead |
| Chunks | Sizes around 5 MB, 64 MB and exact multiples | Ranges are contiguous, cover the file and satisfy platform limits |
| Crash | Kill the process before, during and after the commit request | Resume, resume, reconcile. Never two posts |
| Lost reply | Fake server accepts the final request, then drops the connection | Reconciled, or `needs_review` |
| Schedule | Clock jumps two days ahead | Each of the three policies behaves as documented |
| Duplicates | Same sidecar twice; UI double-click; same video with a new title | One post; one post; a warning to confirm |
| Tokens | Refresh returns `invalid_grant`; two jobs refresh together | Account pauses and you are notified; only one refresh call is sent |
| Safe Mode | Request `public` on all platforms | No public request leaves the app |
| Secrets | Run every flow, then search logs and events for seeded fake tokens | Zero matches, including `httpx` and `uvicorn` logs |
| Local security | Requests with a foreign `Host` or `Origin`; LAN bind without a key | Rejected; startup refused |
| Watch folder | Slow copy, JSON first, locked file, broken JSON | Waits, waits, waits, rejected with a reason |

### 6.2 Low-spec check, on the actual small PC

- [ ] `doctor` reports profile `low`.
- [ ] Idle memory after 10 minutes is at or below about 120 MB, and CPU is near 0%. *(Design target; not yet measured.)*
- [ ] Uploading a 1 GB video keeps memory within about 60 MB of idle.
- [ ] The PC stays usable while uploading.
- [ ] Unplugging the network for 2 minutes mid-upload leads to a resume.
- [ ] A reboot mid-upload leads to a resume after log-on.

### 6.3 Definition of Done before public posting

- [ ] All automated tests pass.
- [ ] Each platform has had 3 successful private/draft posts, including one scheduled.
- [ ] Kill-and-restart was tried once per platform with real uploads: no duplicates.
- [ ] Khmer title, description and hashtags look right **on a phone** on each platform.
- [ ] Google app is *In production* and has stayed logged in for more than 7 days.
- [ ] Meta test posts are deleted, the app is Live, and a public post is visible when logged out.
- [ ] Made-for-kids and AI disclosure settings are correct for your content.
- [ ] A backup has been restored successfully once.
- [ ] Notifications arrive for success, failure and "action needed".
- [ ] `.env`, `data/` and `inbox/` are git-ignored, and no secrets are in git history.
- [ ] Then: set `SAFE_MODE_LOCK=false`, turn on production mode, and publish **one** post to **one** platform. Check it before enabling the rest.

---

## Sources

Read on 2026-12-26. Limits change, so the build prompt has the coding agent re-check each page before writing an adapter.

- **YouTube:** [videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert) · [quota costs](https://developers.google.com/youtube/v3/determine_quota_cost) · [resumable upload](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol) · [revision history](https://developers.google.com/youtube/v3/revision_history) · [video resource](https://developers.google.com/youtube/v3/docs/videos) · [thumbnails.set](https://developers.google.com/youtube/v3/docs/thumbnails/set) · [OAuth](https://developers.google.com/identity/protocols/oauth2) · [desktop OAuth](https://developers.google.com/identity/protocols/oauth2/native-app)
- **Meta:** [Reels publishing](https://developers.facebook.com/docs/video-api/guides/reels-publishing) · [Page video publishing](https://developers.facebook.com/docs/video-api/guides/publishing) · [resumable upload](https://developers.facebook.com/docs/graph-api/guides/upload) · [Page videos reference](https://developers.facebook.com/docs/graph-api/reference/page/videos/) · [long-lived tokens](https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived) · [app modes](https://developers.facebook.com/docs/development/build-and-test/app-modes) · [access levels](https://developers.facebook.com/docs/graph-api/overview/access-levels) · [comments](https://developers.facebook.com/docs/graph-api/reference/object/comments/) · [HTTPS and localhost](https://developers.facebook.com/blog/post/2018/06/08/enforce-https-facebook-login/) · [changelog](https://developers.facebook.com/docs/graph-api/changelog) · [TechCrunch on videos becoming reels](https://techcrunch.com/2025/06/17/facebook-announces-that-all-videos-on-its-platform-will-soon-be-shared-as-reels)
- **TikTok:** [direct post](https://developers.tiktok.com/doc/content-posting-api-reference-direct-post) · [draft upload](https://developers.tiktok.com/doc/content-posting-api-reference-upload-video) · [sending chunks](https://developers.tiktok.com/doc/content-posting-api-reference-send-video-file) · [creator info](https://developers.tiktok.com/doc/content-posting-api-reference-query-creator-info) · [status](https://developers.tiktok.com/doc/content-posting-api-reference-get-video-status) · [sharing guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines) · [desktop login](https://developers.tiktok.com/doc/login-kit-desktop) · [token management](https://developers.tiktok.com/doc/oauth-user-access-token-management) · [token refresh](https://developers.tiktok.com/doc/oauth-refresh-a-user-access-token) · [sandbox](https://developers.tiktok.com/doc/add-a-sandbox)

Not from those pages: the Credential Manager size limit, Google's "unverified app" click-through, the Shorts and custom-thumbnail eligibility notes, and Meta's privacy-policy requirement come from general knowledge. Confirm them during setup.
