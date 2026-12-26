# Official Platform API Facts

Checked against official documentation on **2026-12-26**. Re-check before changing any adapter or limit.

## 1. YouTube Data API v3

- **Sources:**
  - `https://developers.google.com/youtube/v3/docs/videos/insert`
  - `https://developers.google.com/youtube/v3/docs/videos`
  - `https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol`
  - `https://developers.google.com/youtube/v3/docs/thumbnails/set`
  - `https://developers.google.com/youtube/v3/determine_quota_cost`
  - `https://developers.google.com/youtube/v3/revision_history`
  - `https://developers.google.com/identity/protocols/oauth2/native-app`
- **Key facts confirmed:**
  - **2026-11-02 policy reversal:** Unverified API projects are **no longer restricted to private-only uploads**. Omitting `status.privacyStatus` now defaults to **`public`**. Always send `privacyStatus` explicitly.
  - **Resumable upload:** `POST https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status` returns the session URI in `Location`. Chunks must be multiples of 256 KiB (except the last). Empty `PUT` with `Content-Range: bytes */TOTAL` queries offset (`308` with optional `Range: bytes=0-N`, `200/201` if finished, `404` if session expired).
  - **Metadata limits:** `snippet.title` max 100 chars (no `<` or `>`). `snippet.description` max **5,000 UTF-8 bytes** (Khmer code points are 3 bytes each; no `<` or `>`). `snippet.tags` max 500 combined chars (tags with spaces count quoted +2 chars; no `<` or `>`).
  - **`publishAt`:** Allowed only with `privacyStatus: "private"`. A past timestamp publishes immediately — re-check just before commit and require at least 15 minutes ahead. Blocked in Safe Mode.
  - **AI disclosure:** `status.containsSyntheticMedia` boolean.
  - **Quota:** `videos.insert` uses its own dedicated daily upload bucket (separate from general operations such as `thumbnails.set`, which resets at midnight Pacific Time). Copy real limits from your project's Quotas page.
  - **OAuth:** Desktop app loopback redirect, PKCE `S256` (base64url), `access_type=offline`, scopes `youtube.upload` and `youtube.readonly`. Apps in *Testing* expire refresh tokens after 7 days (`invalid_grant`).

## 2. Meta / Facebook Pages Graph API

- **Sources:**
  - `https://developers.facebook.com/docs/graph-api/changelog`
  - `https://developers.facebook.com/docs/video-api/guides/reels-publishing`
  - `https://developers.facebook.com/docs/video-api/guides/publishing`
  - `https://developers.facebook.com/docs/graph-api/guides/upload`
  - `https://developers.facebook.com/docs/graph-api/reference/page/videos/`
  - `https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived`
  - `https://developers.facebook.com/docs/development/build-and-test/app-modes`
  - `https://developers.facebook.com/docs/graph-api/overview/access-levels`
- **Key facts confirmed:**
  - **Latest Graph API version:** **`v27.0`** (released November 4, 2026). Always read from `META_GRAPH_VERSION` in `.env` rather than hardcoding.
  - **Pages only:** Personal profiles are not supported. Required permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts` (+ `pages_manage_engagement` for first comments).
  - **Reels flow (`POST /{page_id}/video_reels`):**
    - `upload_phase=start` returns `video_id` and `upload_url`.
    - Transfer bytes to `upload_url` with `Authorization: OAuth <page_token>`, `offset`, and `file_size`.
    - `upload_phase=finish` accepts `video_state` (`DRAFT`, `PUBLISHED`, `SCHEDULED`), `description`, and `is_ai_generated` (boolean).
    - Status resume (`GET /{video_id}?fields=status`): Meta docs reference `uploading_phase.bytes_transferred` (and older guides spell it `bytes_transfered`); the adapter checks `bytes_transfered` first and falls back to `bytes_transferred`.
  - **Regular video flow:** `POST /{app_id}/uploads` -> `POST /upload:{session}` (`file_offset`) -> handle `h` -> `POST graph-video.facebook.com/{version}/{page_id}/videos` (`fbuploader_video_file_chunk`). Draft mode uses `published=false` with `unpublished_content_type=DRAFT` (verify with a live draft test on your Page before relying on it).
  - **Tokens:** Exchange short-lived user token for long-lived user token (`fb_exchange_token`), then request Page token via `/me/accounts`. Store both encrypted.
  - **Visibility / App modes:** Development Mode posts are visible only to app roles; delete test posts before switching to Live. HTTP `localhost` redirect is documented only in Development Mode; provide an Import Token flow for post-Live re-authentication.
  - **Reels limits:** Keep `FB_REEL_MIN_SECONDS` and `FB_REEL_MAX_SECONDS` configurable (blank = let API decide).

## 3. TikTok Content Posting API & Login Kit Desktop

- **Sources:**
  - `https://developers.tiktok.com/doc/content-posting-api-reference-upload-video`
  - `https://developers.tiktok.com/doc/content-posting-api-reference-direct-post`
  - `https://developers.tiktok.com/doc/content-posting-api-reference-send-video-file`
  - `https://developers.tiktok.com/doc/content-posting-api-reference-query-creator-info`
  - `https://developers.tiktok.com/doc/content-posting-api-reference-get-video-status`
  - `https://developers.tiktok.com/doc/content-sharing-guidelines`
  - `https://developers.tiktok.com/doc/login-kit-desktop`
  - `https://developers.tiktok.com/doc/oauth-user-access-token-management`
  - `https://developers.tiktok.com/doc/oauth-refresh-a-user-access-token`
- **Key facts confirmed:**
  - **Personal upload tools & audit:** TikTok's sharing guidelines exclude tools uploading to accounts managed solely by you or your team from public Direct Post audit approval. Plan on **draft-to-inbox** (`SEND_TO_USER_INBOX`) permanently for public posts.
  - **PKCE quirk (Desktop Login Kit):** `code_challenge` is the lowercase **hex** SHA-256 digest of `code_verifier` (not base64url).
  - **Endpoints (`https://open.tiktokapis.com`):**
    - Draft init: `POST /v2/post/publish/inbox/video/init/` (scope `video.upload`; **no caption field**).
    - Direct init: `POST /v2/post/publish/video/init/` (scope `video.publish`; query `POST /v2/post/publish/creator_info/query/` first).
    - Status fetch: `POST /v2/post/publish/status/fetch/` (rate limit: 30 req/min/token).
    - Token / refresh: `POST /v2/oauth/token/`. Refresh tokens rotate on every refresh — persist the new pair atomically before using the new access token.
  - **Caption length:** Measured in **UTF-16 code units** (emoji = 2 units); video `post_info.title` max **2,200 UTF-16 code units**.
  - **Chunks:** 5–64 MB (adapter clamps to 6–64 MB × 1,000,000 bytes for decimal/binary safety); files ≤ chunk size go whole; `total_chunk_count = floor(size / step)` and the final chunk absorbs the remainder.
  - **Transfer statuses:** `206` continue, `201` done, `416` resend from server byte offset, `403` upload URL expired (1 hour lifetime) -> safe to re-init before commit.
  - **Pending drafts cap:** Maximum **5 pending inbox shares per rolling 24 hours** (`spam_risk_too_many_pending_share` -> `QuotaError`).
  - **HTTP 200 errors:** TikTok can return `error.code != "ok"` inside HTTP 200 JSON responses; always inspect `error.code`.
