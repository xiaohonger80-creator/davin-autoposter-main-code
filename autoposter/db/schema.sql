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
