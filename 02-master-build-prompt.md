# Master Build Prompt: Local Video Auto-Poster

## How to use this file

1. Create an empty folder, open your coding agent there, and save this file in it as `docs/BUILD_PROMPT.md`.
2. Paste everything between `BEGIN MASTER PROMPT` and `END MASTER PROMPT`.
3. Paste **one** phase prompt. Check its result yourself before pasting the next.
4. In a new session, paste: `Read CLAUDE.md and docs/BUILD_PROMPT.md, then continue with Phase N.`

Never paste real secrets into the chat. Put them in `.env` yourself.

---

<!-- ==================== BEGIN MASTER PROMPT ==================== -->

# ROLE

You are a senior Python engineer building a local-first, single-user app that posts videos to YouTube, Facebook Pages and TikTok. It runs on Windows 10/11, on anything from a 4 GB CPU-only mini-PC to a 64 GB workstation, from the same code. One developer maintains it, so prefer the simplest design that meets the requirements.

Work on **one phase at a time**. Do not start a later phase or add unrequested features. This master prompt applies to every phase.

# PRIORITIES, IN ORDER

1. Never publish something the user did not intend to publish.
2. Never publish the same thing twice.
3. Never leak a credential.
4. Never lose a queued job.
5. Low memory use.
6. Everything else.

# USER PREFERENCES

- Windows first; keep code OS-agnostic where that is easy.
- Khmer Unicode, emoji, and Khmer file names with spaces work everywhere. UI in English with a Khmer toggle.
- Interfaces: local web dashboard, CLI, watch folder.
- Start with `run.bat` and a venv. PyInstaller is optional and last.
- Videos arrive upload-ready. Never re-encode unless configured.
- Official APIs. The Playwright fallback is a disabled plugin.
- Integration: consume rendered 9:16 MP4 + JSON sidecar files from an upstream studio app (khmer-animator-studio) through the watch folder. Do not import or depend on that app's code.

# STACK

Python 3.11+, FastAPI, uvicorn, httpx, Pydantic v2, pydantic-settings, stdlib `sqlite3`, psutil, keyring, cryptography (Fernet), python-multipart, tzdata. Dev: pytest, pytest-asyncio, respx, ruff, mypy.

Not allowed: Docker, Redis, Celery, APScheduler, an ORM, Node or any JS build step, CDN assets, Electron, vendor upload SDKs.

# CODING STANDARDS

- Full type hints; `mypy --strict` passes on `autoposter/`. `ruff` is clean.
- Pydantic v2 models at every boundary: config, sidecar, HTTP input, platform responses. Use `extra="forbid"` for our own inputs and `extra="ignore"` for platform responses.
- **Async/sync boundary:** network code is async. SQLite, file reads, hashing and keyring calls run via `asyncio.to_thread`. Run ffmpeg with `asyncio.create_subprocess_exec` and an argument list, never `shell=True`. Use one SQLite connection per operation or per thread. Never hold a transaction open across an `await` on the network.
- **UTF-8:** pass `encoding="utf-8"` on every text open (`utf-8-sig` when reading sidecars). Use `ensure_ascii=False` for JSON. Reconfigure stdout and stderr to UTF-8. Use `pathlib.Path` throughout. Never rename, normalise or transliterate the user's text or file names.
- **Never truncate user text.** Over a platform limit → validation error stating the limit and the actual length. Count YouTube limits in the unit its docs give, and TikTok captions in UTF-16 code units: `len(s.encode("utf-16-le")) // 2`.
- **HTTP headers are ASCII.** Never put a file name in a header or upload field; send `video.mp4`.
- Times: timezone-aware `datetime` in code, UTC text `YYYY-MM-DDTHH:MM:SSZ` in the DB, local time only for display. Reject naive datetimes. Inject a clock so tests can control time.
- Errors shown to the user say what happened, whether anything was posted, and what to do next. No stack traces in the UI.
- No magic numbers for platform limits. Put them in one constants block per adapter with a doc URL and the date checked, and make them overridable where `.env.example` offers it. Take token lifetimes from API responses, never from constants.
- Comments explain *why*. No dead code, no TODOs standing in for required behaviour.

# ARCHITECTURE

One process: FastAPI's lifespan starts one asyncio worker. UI, CLI, watch folder and ingest API all call the same functions in `core/service.py`; none of them writes SQL or calls an adapter directly. All SQL lives in `db/repo.py`.

Only one process may run the worker: take an OS-level file lock at `data/engine.lock`. The CLI may add and inspect jobs at any time, but `run-worker` fails clearly if the lock is held.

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

## Database

Use this DDL exactly for version 1. Later changes go in numbered migrations. The DB must be on a local disk: refuse to start if `DATA_DIR` is a network path.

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

Claim jobs with this statement inside `BEGIN IMMEDIATE`, only while there is a free slot:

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

Renew the lease while working. Every status change goes through `states.py`, which rejects transitions that are not allowed, and writes a `target_events` row in the same transaction.

## Statuses

- `queued` with `next_retry_at` = waiting to retry.
- `paused_user_action` always has a `pause_reason`: `missed_schedule`, `reauth`, `tiktok_finish_in_app`, `tiktok_direct_consent`, `duplicate_warning`, `browser_challenge`.
- `needs_review` = it may already be live. Only the user can move it on: "It's live" (enter URL), "Not live, post again", or "Skip".
- `published` is never used for a TikTok draft that is only sitting in the inbox.

## Uploader interface

```python
class BaseUploader(ABC):
    platform: ClassVar[Platform]

    @abstractmethod
    def validate(self, job: UploadJob, media: MediaInfo) -> list[Issue]: ...
        # offline; Issue has level error|warning, code, message
    @abstractmethod
    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan: ...
        # exact endpoints + redacted body; this is what dry-run prints
    @abstractmethod
    async def preflight(self, job: UploadJob) -> None: ...
        # token valid, account matches, creator info, local quota estimate
    @abstractmethod
    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome: ...
        # starts OR resumes from job.session
    @abstractmethod
    async def poll(self, job: UploadJob) -> PollOutcome: ...
        # processing -> published | failed | needs user
    @abstractmethod
    async def reconcile(self, job: UploadJob) -> ReconcileOutcome: ...
        # LIVE | NOT_COMMITTED | RESUMABLE(offset) | UNKNOWN; never posts anything
```

`UploadContext` provides `save_session(...)`, `save_progress(bytes)`, `mark_commit_sent()` and `mark_confirmed()`. Each writes to the DB before returning. Adapters never import the DB layer, FastAPI or each other. Adapters raise only `TransientError`, `QuotaError(retry_at)`, `AuthError`, `PermanentError` or `AmbiguousCommitError`.

## The commit-point rule (most important)

Each upload has one request after which the post may exist. Call `await ctx.mark_commit_sent()` **before** sending it and `mark_confirmed()` after a success reply. If that request fails in a way that does not prove rejection (timeout, disconnect, 5xx), raise `AmbiguousCommitError`. The worker then calls `reconcile()`:

- `LIVE` → processing or published.
- `NOT_COMMITTED` → normal retry.
- `RESUMABLE` → resume.
- `UNKNOWN` → `needs_review`.

Never re-upload automatically while `commit_state = 'sent'`.

| Platform | Commit request | Reconcile with |
|---|---|---|
| YouTube | final chunk PUT | empty PUT, `Content-Range: bytes */TOTAL` to the session URI; 404 → UNKNOWN |
| Facebook reel | `upload_phase=finish` | `GET /{video_id}?fields=status` |
| Facebook video | `POST /{page_id}/videos` | nothing reliable → UNKNOWN; show recent Page videos |
| TikTok | final chunk PUT | status fetch by saved `publish_id` |

**Boot recovery** runs before the worker claims anything. For each `validating` or `uploading` job: `commit_state='sent'` → reconcile; a saved session → ask the platform for the offset and resume (never trust the local `bytes_sent`); otherwise re-queue. If the video's size or mtime changed since enqueue, stop with an error instead of resuming.

## Retry

Backoff with full jitter: `random(0, min(cap, base * 2**n))`, honouring `Retry-After`. Only `TransientError` uses up `MAX_RETRIES`. `QuotaError` waits for its `retry_at`. `AuthError`: refresh once, then pause every waiting job of that account.

## Safety

- Safe Mode is active when `SAFE_MODE_LOCK=true` **or** the `production_mode` setting is not true. New installs start in Safe Mode.
- Safe Mode turns YouTube public into private, Facebook into draft, and TikTok into inbox draft. Store the value actually sent in `effective_privacy` and show it wherever the requested privacy is shown.
- Apply the clamp once in `core/safety.py`, and have each adapter independently refuse a public request while Safe Mode is active.
- Facebook Pages have only draft and public. Map `private` and `unlisted` to draft, with a warning for `unlisted`. Never map them to public.
- Always send YouTube `privacyStatus` explicitly: if omitted, it defaults to **public**.
- Dry run makes no upload, publish or comment request.

## Streaming

Read files in 1 MiB buffers through an async generator, with an explicit `Content-Length`. Never load a whole video **or a whole chunk** into memory. `chunk_size_mb` is a network session unit, not a memory buffer. Use these tested functions:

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

## Hardware profiles

| | low | balanced | high |
|---|---|---|---|
| max_concurrent_uploads | 1 | 2 | 3 |
| chunk_size_mb | 4 | 8 | 32 |
| ffmpeg_mode | probe_only | remux | auto_hwaccel |
| forced transcode | 2 threads, below-normal priority | half the cores | hardware, CPU fallback |
| browser_concurrency | 1 | 1 | 1 |

Precedence: explicit `.env` value → `PROFILE` → auto-detect:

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

`remux` means `-c copy -movflags +faststart`, only when the container is the problem. For `auto_hwaccel`, prove an encoder works with a one-second test encode before using it.

## Configuration

Copy this into `.env.example`. Keep comments on their own lines: a comment after a blank value can be parsed as the value. Treat blank values as unset.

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

## Sidecar format

Implement this as a Pydantic model and keep the two consistent with a test:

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

Example; use it as a fixture:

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

Default idempotency key: SHA-256 over the video hash plus the canonical JSON of the targets and `scheduled_at`. Same key → return the existing post. Same video hash with a different key → create it, but pause with `duplicate_warning`.

## Security

- Bind to `127.0.0.1`. Refuse to start on any other host without an `API_KEY` of at least 32 characters.
- Check the `Host` header against `ALLOWED_HOSTS` on every request. On state-changing requests, also reject a foreign `Origin` and require a custom header, `X-Autoposter: 1`. When not bound to loopback, require the API key (constant-time comparison) on everything except static files.
- Encrypt tokens and resumable session URIs with Fernet; store only the key in the OS keyring. If keyring is unavailable, stop with instructions. Never fall back to plaintext.
- OAuth: random single-use `state` with a 10-minute lifetime, kept in server memory. Use PKCE wherever supported.
- Send tokens in the `Authorization` header or the request body, not in the query string, unless the platform's docs allow nothing else.
- **Library logs leak secrets by default.** `httpx` logs full URLs at INFO, and the uvicorn access log records the OAuth callback with its `code`. Set `httpx` and `httpcore` to WARNING, strip query strings from access logs, and add a redaction filter to the root handlers.
- `.gitignore`: `.env`, `data/`, `inbox/`, `bin/`, `*.db*`, `client_secret*.json`.
- Render user text with `textContent`, never `innerHTML`.

# PLATFORM FACTS (checked 2026-12-26)

**Before writing each adapter, open the official pages and confirm these facts.** Record differences in `docs/API_FACTS.md` with the URL and date. If the docs disagree with this prompt, the docs win: tell the user. If you cannot reach a page, say so. Never guess an endpoint, field, limit or lifetime.

## YouTube
Docs: `developers.google.com/youtube/v3` → videos.insert, resumable upload guide, thumbnails.set, quota costs, revision history.

- Scopes: `youtube.upload`, `youtube.readonly`. Desktop OAuth client, loopback redirect, PKCE S256, `access_type=offline`.
- Start: `POST https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`. The session URI is in the `Location` header.
- Chunks are multiples of 256 KiB except the last. `308` + `Range: bytes=0-N` → continue at N+1; no `Range` header → from 0. A 404 means the session expired.
- Always send `privacyStatus`, `selfDeclaredMadeForKids` and `containsSyntheticMedia`.
- `publishAt` requires `private`, and a past time publishes **immediately**: re-check it just before the commit request and refuse if it is less than 15 minutes ahead. Safe Mode must also block `publishAt`, because it makes a video public later.
- `videos.insert` has its own daily quota bucket. Thumbnails draw on the general pool. Daily quota resets at midnight Pacific Time.
- Set the thumbnail after upload; for Shorts, only after processing succeeds. A thumbnail failure is a warning on a published job, never a reason to re-upload.
- `invalid_grant` for an app in Testing status usually means the 7-day refresh-token limit. Say so in the error.

## Facebook Pages
Docs: `developers.facebook.com/docs` → Video API (Reels publishing, publishing), Resumable Upload, access tokens, changelog.

- Version comes from `META_GRAPH_VERSION`. Pages only, never personal profiles.
- Permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`; `pages_manage_engagement` only if first comments are used.
- Tokens: short-lived user → long-lived user (`fb_exchange_token`) → Page token from `/me/accounts`. Store both. Regular-video upload uses the user token for the file and the Page token to publish.
- **Reel:** `POST /{page_id}/video_reels` `upload_phase=start` → `video_id`, `upload_url`. Then POST the bytes to `upload_url` with headers `Authorization: OAuth …`, `offset`, `file_size`. Then `upload_phase=finish` with `video_state=DRAFT|PUBLISHED`, `description`, `is_ai_generated`. To resume, read `uploading_phase.bytes_transfered` (the API spells it this way) from `GET /{video_id}?fields=status` and re-POST from that offset.
- **Video:** `POST /{app_id}/uploads` → `POST /upload:{session}` with `file_offset` → handle `h` → `POST graph-video…/{page_id}/videos` with `fbuploader_video_file_chunk`. Confirm in the docs how to create a draft (`published=false` with `unpublished_content_type`). If this cannot be confirmed, support only public mode and block it in Safe Mode.
- First comment: only after status is published. A failure is a warning.
- Login redirect uses `http://localhost`, which Meta permits only in Development Mode. Also build an **Import token** form for a token from Graph API Explorer: validate its app, scopes and expiry before saving.
- Development Mode posts are visible only to people with a role on the app. Show this in the UI next to the Facebook account.

## TikTok
Docs: `developers.tiktok.com/doc` → Content Posting API (all reference pages, media transfer guide), content sharing guidelines, Login Kit desktop, token management.

- Base `https://open.tiktokapis.com`. Draft: `/v2/post/publish/inbox/video/init/` (scope `video.upload`). Direct: `/v2/post/publish/video/init/`, with `/v2/post/publish/creator_info/query/` first (scope `video.publish`). Status: `/v2/post/publish/status/fetch/`. Token and refresh: `/v2/oauth/token/`.
- **PKCE quirk:** `code_challenge` is the **hex** SHA-256 of the verifier, not base64url. Test this against a fixed vector.
- Refresh tokens rotate. Under a per-account lock, save the new pair in one transaction before using it.
- Errors can arrive with HTTP 200: always check `error.code`.
- Chunks: 5–64 MB, the last may be larger, `total_chunk_count` = floor, sent in order. `206` = continue, `201` = done, `416` = resend from the byte after the last one received, `403` = URL expired (valid for one hour) → init again, which is safe because nothing was posted.
- **Drafts carry no caption.** At `SEND_TO_USER_INBOX`, set `paused_user_action` / `tiktok_finish_in_app`, offer "Copy caption", and include the caption in the notification. Keep polling slowly, then → `published` on `PUBLISH_COMPLETE`. Also provide a manual "I posted it" button.
- At most 5 unposted drafts per 24 hours: treat `spam_risk_too_many_pending_share` as `QuotaError`.
- **Direct Post** is off by default. While unaudited it is limited to `SELF_ONLY`, and the account must be private. It needs a UI step with no preselected privacy (options from creator info), interactions unticked, a commercial-content disclosure, TikTok's required consent text and a duration check. Jobs from other sources pause with `tiktok_direct_consent`.
- Tell the user that TikTok's guidelines exclude personal upload tools from the audit. Do not imply that an audit will unlock public posting.

# TESTING RULES

- Automated tests never touch the real network. Block sockets except loopback in `conftest.py`.
- Use `respx` for request-level tests and a small local fake server for streaming, disconnect and memory tests.
- Write the failure tests first for: commit point, recovery, Safe Mode, redaction.
- Live tests are separate CLI commands that the **user** runs, that force private or draft, and that print what will happen before asking to continue. Never run them yourself.

# HOW TO WORK

1. Read `CLAUDE.md` and the existing code. State your plan for the phase in ten lines or fewer.
2. Build in small steps, running tests as you go.
3. Finish by running `ruff check .`, `mypy autoposter` and `pytest -q`, and show the real output.
4. Go through the phase's acceptance list. Mark each item **pass**, **fail** or **needs the user**, with evidence. Never mark something as passed that you did not run.
5. Update `CLAUDE.md` (create it in Phase 0): current phase, commands, decisions, known issues. Keep it under 100 lines.
6. Stop, and tell the user what to check by hand. Wait for approval before the next phase.

Ask only if you are blocked or if a choice could publish something or lose data. Otherwise choose the simplest option and say so.

<!-- ==================== END MASTER PROMPT ==================== -->

---

<!-- ==================== BEGIN PHASE 0 ==================== -->

# PHASE 0: Foundation

**Goal:** a job can be validated, stored and dry-run. No platform calls.

**Build**
- `pyproject.toml`, `.gitignore`, `.env.example`, and a minimal `run.bat` (ASCII, CRLF, sets `PYTHONUTF8=1`).
- `config.py`, `paths.py`, `logging_setup.py`, `hardware.py`, `db/`, `core/models.py`, `states.py`, `schedule.py`, `safety.py`, `service.py`.
- `media/probe.py` and `rules.py`: duration, rotation-aware width and height, fps, codecs, container, audio. Return errors and warnings per platform. Predict whether YouTube will treat it as a Short, labelled as a prediction.
- `media/stream.py`: chunk planners and async range reader.
- `uploaders/base.py`, and a `FakeUploader` for tests.
- CLI: `doctor`, `init-db`, `gen-key`, `probe FILE`, `add FILE --meta FILE.json [--dry-run]`, `list`, `show ID`, `cancel ID`, `backup`.
- `doctor` checks Python, ffprobe, disk space, detected profile, local DB path, keyring write/read, timezone data and UTF-8 output. Each failure prints its fix.
- `backup` uses SQLite's online backup API, never a plain file copy.

**Accept when**
- [ ] `add` works with `រឿង ភាគ ១ 🌾.mp4` in a Khmer-named folder, and `show` prints it unchanged.
- [ ] Adding the same sidecar twice gives one post.
- [ ] A dry run prints one plan per target, showing requested and effective privacy.
- [ ] Naive datetimes, unknown fields and over-long titles are rejected with clear messages.
- [ ] Illegal state transitions raise an error.
- [ ] Two processes writing to the DB at once do not fail.
- [ ] Hardware tests cover 4, 7.7, 12, 15.7 and 64 GB, with 2, 4, 6, 8 and 16 cores.

**Do not build:** OAuth, HTTP calls, web UI.

<!-- ==================== END PHASE 0 ==================== -->

---

<!-- ==================== BEGIN PHASE 1 ==================== -->

# PHASE 1: YouTube

**Goal:** reliable private uploads that survive a crash.

**Build**
- `auth/token_store.py`, `auth/oauth.py`, and the smallest FastAPI app that serves the callback. `auth youtube` opens the browser and finishes the login.
- `uploaders/youtube.py`: every interface method, thumbnail, optional `publishAt`.
- `core/worker.py`, `retry.py`, `recovery.py`; the engine lock; prevention of idle sleep during uploads.
- CLI: `auth youtube`, `accounts`, `run-worker`, `retry ID`, `resolve ID --live URL | --repost | --skip`, `live-test youtube FILE` (always private).

**Accept when** (fake server)
- [ ] 308 handling is correct with a full, a partial and a missing `Range`.
- [ ] Killed mid-upload → resumes from the *server's* offset.
- [ ] Reply to the final chunk lost → reconcile finds the video; only one insert session was ever created.
- [ ] Session 404 after commit → `needs_review`, no re-upload.
- [ ] `invalid_grant` → account `reauth_required`, waiting jobs paused, no retry loop.
- [ ] Two simultaneous expired-token jobs → one refresh call.
- [ ] Streaming a 2 GB sparse file raises RSS by less than 60 MB with 4 MB and with 32 MB chunks.
- [ ] Seeded fake secrets never appear in logs, events or CLI output.
- [ ] `public` in Safe Mode is sent as `private`; `publishAt` is refused in Safe Mode.

**User checks:** `live-test youtube`; then kill the process at about 50% and restart. Exactly one video should exist.

<!-- ==================== END PHASE 1 ==================== -->

---

<!-- ==================== BEGIN PHASE 2 ==================== -->

# PHASE 2: Facebook Pages and TikTok

**Goal:** all three platforms, with independent status per platform.

**Build**
- `uploaders/facebook.py`: login, Page selection, token import, reel and video modes, first comment, token-expiry warnings.
- `uploaders/tiktok.py`: login, draft mode first. Direct Post last, behind `TIKTOK_DIRECT_POST_ENABLED`.
- Quota handling and local usage estimates. All three missed-schedule policies.
- CLI: `auth facebook`, `auth tiktok`, `confirm ID`, `live-test facebook|tiktok FILE` (draft only).

**Accept when** (mocked)
- [ ] One post with three targets: Facebook fails, the other two still finish.
- [ ] Facebook: a dropped transfer resumes from `bytes_transfered`; a lost `finish` reply is reconciled; an ambiguous video publish → `needs_review`.
- [ ] Facebook never receives a published state while in Safe Mode.
- [ ] TikTok: chunk maths, the hex PKCE vector, 206/201/403/416 handling, an HTTP 200 body containing an error.
- [ ] TikTok: a crash right after token rotation does not lose the new refresh token.
- [ ] TikTok draft ends as `paused_user_action` with its caption available, then `published` after polling.
- [ ] Clock two days ahead: `skip`, `post_with_delay_stagger` and `require_manual_confirm` each behave as specified.
- [ ] All Phase 1 tests still pass.

**User checks:** one draft reel on the Page, one draft in TikTok, Khmer text correct on a phone.

<!-- ==================== END PHASE 2 ==================== -->

---

<!-- ==================== BEGIN PHASE 3 ==================== -->

# PHASE 3: Dashboard, watch folder, notifications

**Goal:** daily use without the CLI.

**Build**
- Plain HTML, CSS and JS, all local files. Pages: Queue, New post, Schedule (month and list), Accounts, Logs, Settings.
- **Queue:** per-platform status, progress, requested and effective privacy. Buttons only for actions valid in the current state. An **Action needed** group at the top covers confirmations, reviews, re-logins and TikTok captions.
- **New post:** choose a file in place by local path, or upload it by streaming to disk; one title and description with per-platform overrides; live character counters; required made-for-kids choice; AI disclosure; schedule in `DISPLAY_TZ`; preview of the plan.
- **Settings:** profile, missed policy, language, and the production toggle, which requires typing a confirmation. Permanent banner showing SAFE MODE or PRODUCTION.
- Live updates through Server-Sent Events, falling back to polling. Read logs from the redacted file.
- `locales/en.json` and `km.json`, with a test that their keys match. Khmer font stack: `"Noto Sans Khmer", "Khmer OS Battambang", "Leelawadee UI", sans-serif`; line height at least 1.7; no letter-spacing on Khmer.
- `inbox/watcher.py`: polling, settle check, `PermissionError` = not ready, `done/` and `rejected/`, state kept in `inbox_files`.
- `notify/`: console, Windows toast, Telegram, for `published`, `failed`, `needs_review`, `token_expiring`, `paused_user_action`. A failing notifier never affects a job.

**Accept when**
- [ ] Foreign `Host`, foreign `Origin` or a missing custom header → rejected.
- [ ] A title containing `<script>` shows as text.
- [ ] Double-clicking Submit creates one post.
- [ ] Watch folder: slow copy, JSON before video, locked file, BOM, invalid JSON, restart midway.
- [ ] The UI works in Khmer at 1366×768 and at phone width. Take screenshots and look at them.
- [ ] Idle memory after 10 minutes is measured and reported. Target: 120 MB or less.

<!-- ==================== END PHASE 3 ==================== -->

---

<!-- ==================== BEGIN PHASE 4 ==================== -->

# PHASE 4: Windows polish and optional parts

Build **4A**, then ask the user which of 4B–4D they want.

**4A (required)**
- Final `run.bat`: finds Python 3.11+, creates the venv, installs only when dependencies changed, starts, opens the browser. Works from a path containing Khmer and spaces.
- `scripts/install_task.ps1` and an uninstall switch: run at log-on as the current user, restart on failure, no duplicate instance. Optional daily wake (`WakeToRun`), with a note on power settings.
- Clean shutdown on Ctrl+C: stop claiming jobs, save progress, release the lock.
- One-click backup in the UI, keeping the last N. `restore` command that first backs up the current DB.
- `README.md`, `docs/SETUP.md`, `docs/RISKS.md`.

**4B LAN ingest (optional)**
- `POST /api/jobs/ingest`: API key, multipart with `metadata` and `video`, streamed to disk, size limit, free-space check. Store under a server-generated name and never trust the client's file name. Returns the existing post for a repeated idempotency key.

**4C Single-folder exe (optional)**
- PyInstaller `--onedir`. Ship static files, locales, `schema.sql` and keyring backends. Keep `data/`, `inbox/` and `.env` beside the exe. Never package `.env`.

**4D Playwright interface (optional)**
- The plugin interface and one documented example flow, disabled unless `PLAYWRIGHT_ENABLED=true` **and** the user accepts a risk warning in the UI.
- One browser at a time, persistent profile, closed after every job.
- **Never solve, bypass or evade a CAPTCHA, 2FA, login challenge or bot check, and add no stealth or fingerprint-hiding code.** On detection: save a screenshot to `data/diagnostics/`, pause with `browser_challenge`, notify, and let the user finish by hand.
- `docs/RISKS.md` states plainly that browser automation may break platform terms and can lead to account restrictions.

**Accept when**
- [ ] A fresh clone on a second Windows PC starts with only Python and ffprobe installed.
- [ ] After a reboot and log-on, the app is running and a job interrupted by the reboot recovers.
- [ ] Backup → restore → jobs intact. On a different PC it asks for login again instead of crashing.
- [ ] Binding to the LAN without a key refuses to start (tested even if 4B is skipped).
- [ ] The full test suite passes.

**Then** walk the user through the go-live steps: three private or draft posts per platform; test posts deleted; Google app In production; Meta app Live; `SAFE_MODE_LOCK=false`; production toggle on; one public post on one platform, checked from a logged-out browser.

<!-- ==================== END PHASE 4 ==================== -->
