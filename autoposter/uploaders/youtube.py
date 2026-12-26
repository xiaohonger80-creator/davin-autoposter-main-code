"""YouTube Data API v3 adapter (OAuth Desktop PKCE, resumable upload, reconcile, thumbnail)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from autoposter.auth.oauth import pkce_challenge_s256
from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings
from autoposter.core.models import (
    CommitState,
    Issue,
    IssueLevel,
    MediaInfo,
    Platform,
    Sidecar,
    UploadJob,
    UploadPlan,
)
from autoposter.core.retry import next_pacific_midnight_utc, parse_retry_after
from autoposter.core.safety import assert_not_public_in_safe_mode
from autoposter.core.schedule import Clock, SystemClock, format_utc, parse_utc
from autoposter.logging_setup import register_secret
from autoposter.media.rules import validate_youtube
from autoposter.media.stream import MIB, iter_file_range, plan_youtube
from autoposter.uploaders.base import (
    AmbiguousCommitError,
    AuthError,
    BaseUploader,
    PermanentError,
    PollOutcome,
    QuotaError,
    ReconcileOutcome,
    ReconcileState,
    TransientError,
    UploadContext,
    UploadOutcome,
    build_offline_plan,
)

# ---------------------------------------------------------------------------
# YouTube Data API v3 constants (checked 2026-12-26)
# Docs:
#   https://developers.google.com/youtube/v3/docs/videos/insert
#   https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol
#   https://developers.google.com/youtube/v3/revision_history
#   https://developers.google.com/identity/protocols/oauth2/native-app
# ---------------------------------------------------------------------------
YOUTUBE_CHECKED_DATE = "2026-12-26"
YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
YOUTUBE_DEFAULT_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
YOUTUBE_DEFAULT_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_DEFAULT_API_BASE = "https://www.googleapis.com"
YOUTUBE_DEFAULT_UPLOAD_BASE = "https://www.googleapis.com"
YOUTUBE_MIN_PUBLISH_AT_LEAD_MINUTES = 15
YOUTUBE_UPLOAD_QUOTA_BUCKET = "youtube.upload"
_RANGE_RE = re.compile(r"bytes=(\d+)-(\d+)", re.IGNORECASE)


def parse_range_header(header_value: str | None) -> int:
    """Return next byte offset from a YouTube 308 Range header (missing -> 0)."""
    if not header_value:
        return 0
    match = _RANGE_RE.search(header_value)
    if not match:
        return 0
    end_inclusive = int(match.group(2))
    return end_inclusive + 1


def build_youtube_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_verifier: str,
    auth_url: str = YOUTUBE_DEFAULT_AUTH_URL,
) -> str:
    """Build Google OAuth consent URL with PKCE S256 and offline access."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": pkce_challenge_s256(code_verifier),
        "code_challenge_method": "S256",
    }
    return f"{auth_url}?{urlencode(params)}"


def _extract_google_error(resp: httpx.Response) -> tuple[str, str]:
    try:
        payload = resp.json()
    except ValueError:
        return f"http_{resp.status_code}", resp.text[:300] or f"HTTP {resp.status_code}"
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            errors = err.get("errors")
            reason = ""
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason") or "")
            msg = str(err.get("message") or f"HTTP {resp.status_code}")
            return reason or str(err.get("code") or resp.status_code), msg
        if isinstance(err, str):
            desc = str(payload.get("error_description") or err)
            return err, desc
    return f"http_{resp.status_code}", f"HTTP {resp.status_code}"


class YouTubeUploader(BaseUploader):
    """Official YouTube Data API v3 resumable uploader using httpx."""

    platform: ClassVar[Platform] = Platform.YOUTUBE

    def __init__(
        self,
        settings: Settings,
        token_store: TokenStore,
        *,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
        usage_counter: Callable[[Platform, int, str, str], tuple[int, str | None]] | None = None,
        auth_url: str = YOUTUBE_DEFAULT_AUTH_URL,
        token_url: str = YOUTUBE_DEFAULT_TOKEN_URL,
        api_base_url: str = YOUTUBE_DEFAULT_API_BASE,
        upload_base_url: str = YOUTUBE_DEFAULT_UPLOAD_BASE,
    ) -> None:
        self._settings = settings
        self._tokens = token_store
        self._usage_counter = usage_counter
        self._clock = clock or SystemClock()
        self._client = client
        self._owns_client = client is None
        self._auth_url = auth_url
        self._token_url = token_url
        self._api_base = api_base_url.rstrip("/")
        self._upload_base = upload_base_url.rstrip("/")

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0)
            self._client = httpx.AsyncClient(timeout=timeout)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def exchange_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        """Exchange authorization code for tokens and fetch channel profile."""
        if not self._settings.youtube_client_id or not self._settings.youtube_client_secret:
            raise AuthError(
                "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET must be set in .env."
            )
        register_secret(code)
        client = self._get_client()
        resp = await client.post(
            self._token_url,
            data={
                "code": code,
                "client_id": self._settings.youtube_client_id,
                "client_secret": self._settings.youtube_client_secret.get_secret_value(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            },
        )
        if resp.status_code != 200:
            code_name, msg = _extract_google_error(resp)
            raise AuthError(f"YouTube OAuth token exchange failed ({code_name}): {msg}")
        tok_data: dict[str, Any] = resp.json()
        access_token = str(tok_data["access_token"])
        register_secret(access_token)
        refresh_token = tok_data.get("refresh_token")
        if isinstance(refresh_token, str):
            register_secret(refresh_token)
        expires_in = tok_data.get("expires_in")
        access_expires_at = (
            format_utc(self._clock.now() + timedelta(seconds=int(expires_in)))
            if isinstance(expires_in, (int, float))
            else None
        )
        channel = await self._fetch_my_channel(access_token)
        return {
            "channel_id": channel["id"],
            "display_name": channel["title"],
            "access_token": access_token,
            "refresh_token": str(refresh_token) if refresh_token else None,
            "scopes": str(tok_data.get("scope") or " ".join(YOUTUBE_SCOPES)),
            "access_expires_at": access_expires_at,
        }

    async def _fetch_my_channel(self, access_token: str) -> dict[str, str]:
        client = self._get_client()
        resp = await client.get(
            f"{self._api_base}/youtube/v3/channels",
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code == 401:
            raise AuthError("YouTube token rejected when reading channel profile.")
        if resp.status_code != 200:
            code_name, msg = _extract_google_error(resp)
            raise PermanentError(f"Failed to read YouTube channel ({code_name}): {msg}")
        data = resp.json()
        items = data.get("items") or []
        if not items:
            raise PermanentError(
                "No YouTube channel found on this Google account. Create a channel first."
            )
        item = items[0]
        return {
            "id": str(item["id"]),
            "title": str(item.get("snippet", {}).get("title") or item["id"]),
        }

    async def get_valid_access_token(
        self,
        account_id: int,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Return a valid access token; per-account lock guarantees one refresh at a time."""
        lock = self._tokens.lock_for_account(account_id)
        async with lock:
            stored = self._tokens.get_token(account_id, "user")
            if stored is None:
                raise AuthError(
                    "YouTube account is not connected. Run: python -m autoposter auth youtube"
                )
            now = self._clock.now()
            if not force_refresh and not stored.is_access_expired(now):
                return stored.access_token
            if not stored.refresh_token:
                raise AuthError(
                    "YouTube access token expired and no refresh token is stored. "
                    "Reconnect via: python -m autoposter auth youtube"
                )
            if not self._settings.youtube_client_id or not self._settings.youtube_client_secret:
                raise AuthError("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET missing in .env.")

            client = self._get_client()
            try:
                resp = await client.post(
                    self._token_url,
                    data={
                        "client_id": self._settings.youtube_client_id,
                        "client_secret": self._settings.youtube_client_secret.get_secret_value(),
                        "refresh_token": stored.refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise TransientError(f"Network error refreshing YouTube token: {exc}") from exc

            if resp.status_code != 200:
                code_name, msg = _extract_google_error(resp)
                if code_name == "invalid_grant":
                    raise AuthError(
                        "YouTube refresh token was rejected (invalid_grant). "
                        "If your Google Cloud OAuth app is in 'Testing' status, refresh tokens "
                        "expire after 7 days — move it to 'In production' and reconnect."
                    )
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise TransientError(
                        f"YouTube token refresh temporarily failed ({code_name}): {msg}"
                    )
                raise AuthError(f"YouTube token refresh failed ({code_name}): {msg}")

            payload = resp.json()
            new_access = str(payload["access_token"])
            register_secret(new_access)
            new_refresh = str(payload["refresh_token"]) if payload.get("refresh_token") else None
            if new_refresh:
                register_secret(new_refresh)
            expires_in = payload.get("expires_in")
            expires_at = (
                format_utc(now + timedelta(seconds=int(expires_in)))
                if isinstance(expires_in, (int, float))
                else None
            )
            self._tokens.save_token(
                account_id=account_id,
                kind="user",
                access_token=new_access,
                refresh_token=new_refresh,
                scopes=str(payload.get("scope") or stored.scopes),
                access_expires_at=expires_at,
                refresh_expires_at=None,
                now_utc=format_utc(now),
            )
            return new_access

    def validate(self, job: UploadJob, media: MediaInfo) -> list[Issue]:
        sidecar = Sidecar.model_validate(
            {
                "schema_version": 1,
                "title": job.title,
                "description": job.description,
                "hashtags": job.hashtags,
                "privacy": job.requested_privacy.value,
                "ai_generated": job.ai_generated,
                "targets": {
                    "youtube": {
                        "account": job.options.get("account"),
                        "title": job.options.get("title"),
                        "description": job.options.get("description"),
                        "privacy": job.options.get("privacy"),
                        "tags": job.options.get("tags"),
                        "category_id": job.options.get("category_id", "22"),
                        "made_for_kids": bool(job.options.get("made_for_kids", False)),
                        "native_schedule": bool(job.options.get("native_schedule", False)),
                    }
                },
            }
        )
        assert sidecar.targets.youtube is not None
        issues = validate_youtube(sidecar, sidecar.targets.youtube, media)
        if sidecar.targets.youtube.native_schedule and job.safe_mode:
            issues.append(
                Issue(
                    level=IssueLevel.ERROR,
                    code="yt_publish_at_safe_mode",
                    message=(
                        "YouTube native schedule (publishAt) is blocked while Safe Mode is active "
                        "because it makes the video public automatically later."
                    ),
                )
            )
        return issues

    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan:
        return build_offline_plan(job, media, issues=self.validate(job, media))

    async def preflight(self, job: UploadJob) -> None:
        assert_not_public_in_safe_mode(
            Platform.YOUTUBE, job.effective_privacy, safe_mode=job.safe_mode
        )
        if job.options.get("native_schedule"):
            self._check_publish_at(job)

        # Ensure account has a valid token before allocating an upload session.
        await self.get_valid_access_token(job.account_id)

        limit = self._settings.youtube_daily_upload_soft_limit
        if limit is not None and self._usage_counter is not None:
            now = self._clock.now()
            pacific_midnight = parse_utc(next_pacific_midnight_utc(now)) - timedelta(days=1)
            since_utc = format_utc(pacific_midnight)
            used, _ = self._usage_counter(
                Platform.YOUTUBE, job.account_id, YOUTUBE_UPLOAD_QUOTA_BUCKET, since_utc
            )
            if used >= limit:
                raise QuotaError(
                    f"Reached local YOUTUBE_DAILY_UPLOAD_SOFT_LIMIT ({used}/{limit}). "
                    "Waiting until midnight Pacific Time.",
                    retry_at=next_pacific_midnight_utc(now),
                    code="youtube_soft_limit",
                )

    def _check_publish_at(self, job: UploadJob) -> str:
        if job.safe_mode:
            raise PermanentError(
                "Refused to send YouTube publishAt while Safe Mode is active "
                "(it would publish the video publicly later)."
            )
        if not job.scheduled_at:
            raise PermanentError("native_schedule=true requires scheduled_at to be set.")
        scheduled = parse_utc(job.scheduled_at)
        now = self._clock.now()
        min_time = now + timedelta(minutes=YOUTUBE_MIN_PUBLISH_AT_LEAD_MINUTES)
        if scheduled < min_time:
            raise PermanentError(
                f"YouTube publishAt ({job.scheduled_at}) must be at least "
                f"{YOUTUBE_MIN_PUBLISH_AT_LEAD_MINUTES} minutes in the future; "
                "a past timestamp publishes immediately."
            )
        return job.scheduled_at

    def _build_metadata_body(self, job: UploadJob) -> dict[str, Any]:
        assert_not_public_in_safe_mode(
            Platform.YOUTUBE, job.effective_privacy, safe_mode=job.safe_mode
        )
        title = str(job.options.get("title") if job.options.get("title") is not None else job.title)
        description = str(
            job.options.get("description")
            if job.options.get("description") is not None
            else job.description
        )
        tags = job.options.get("tags") or []
        made_for_kids = job.options.get("made_for_kids")
        if not isinstance(made_for_kids, bool):
            raise PermanentError("YouTube made_for_kids must be explicitly set (true or false).")

        status: dict[str, Any] = {
            # Always send privacyStatus explicitly: omitting it defaults to PUBLIC (2026-11-02).
            "privacyStatus": job.effective_privacy,
            "selfDeclaredMadeForKids": made_for_kids,
            "containsSyntheticMedia": bool(job.ai_generated),
        }
        if job.options.get("native_schedule"):
            publish_at = self._check_publish_at(job)
            status["privacyStatus"] = "private"
            status["publishAt"] = publish_at

        return {
            "snippet": {
                "title": title,
                "description": description,
                "tags": list(tags),
                "categoryId": str(job.options.get("category_id", "22")),
            },
            "status": status,
        }

    async def _init_session(self, job: UploadJob, token: str, ctx: UploadContext) -> str:
        body = self._build_metadata_body(job)
        client = self._get_client()
        url = (
            f"{self._upload_base}/upload/youtube/v3/videos"
            "?uploadType=resumable&part=snippet,status"
        )
        try:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(job.video_size),
                    "X-Upload-Content-Type": "video/mp4",
                },
                content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientError(f"Network error starting YouTube upload session: {exc}") from exc

        if resp.status_code == 401:
            raise AuthError("YouTube access token rejected when creating upload session.")
        if resp.status_code == 403:
            reason, msg = _extract_google_error(resp)
            if reason in {"quotaExceeded", "uploadLimitExceeded"}:
                raise QuotaError(
                    f"YouTube daily quota reached ({reason}): {msg}",
                    retry_at=next_pacific_midnight_utc(self._clock.now()),
                    code=reason,
                )
            raise PermanentError(f"YouTube upload forbidden ({reason}): {msg}")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(
                f"YouTube session init failed (HTTP {resp.status_code}).",
                retry_after_seconds=parse_retry_after(
                    resp.headers.get("Retry-After"), now=self._clock.now()
                ),
            )
        if resp.status_code not in {200, 201}:
            reason, msg = _extract_google_error(resp)
            raise PermanentError(f"YouTube session init rejected ({reason}): {msg}")

        session_uri = str(resp.headers.get("Location") or "")
        if not session_uri:
            raise PermanentError("YouTube did not return a Location header for resumable upload.")
        register_secret(session_uri)
        await ctx.save_session(session_uri=session_uri)
        await ctx.record_usage(YOUTUBE_UPLOAD_QUOTA_BUCKET, 1)
        return session_uri

    async def _query_session_status(
        self,
        session_uri: str,
        total_size: int,
        token: str,
    ) -> ReconcileOutcome:
        client = self._get_client()
        try:
            resp = await client.put(
                session_uri,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Length": "0",
                    "Content-Range": f"bytes */{total_size}",
                },
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientError(f"Network error querying YouTube upload offset: {exc}") from exc

        if resp.status_code in {200, 201}:
            data = resp.json()
            video_id = str(data.get("id") or "")
            return ReconcileOutcome(
                state=ReconcileState.LIVE,
                platform_post_id=video_id or None,
                platform_url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                message="YouTube confirmed upload completed.",
            )
        if resp.status_code == 308:
            offset = parse_range_header(resp.headers.get("Range"))
            return ReconcileOutcome(
                state=ReconcileState.RESUMABLE,
                resume_offset=offset,
                message=f"YouTube session resumable at byte {offset}.",
            )
        if resp.status_code == 404:
            return ReconcileOutcome(
                state=ReconcileState.UNKNOWN,
                message="YouTube resumable session expired (HTTP 404).",
            )
        if resp.status_code == 401:
            raise AuthError("YouTube token rejected when checking upload status.")
        if resp.status_code >= 500 or resp.status_code == 429:
            raise TransientError(f"YouTube status probe failed (HTTP {resp.status_code}).")
        reason, msg = _extract_google_error(resp)
        raise PermanentError(f"YouTube session query failed ({reason}): {msg}")

    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        assert_not_public_in_safe_mode(
            Platform.YOUTUBE, job.effective_privacy, safe_mode=job.safe_mode
        )
        token = await self.get_valid_access_token(job.account_id)
        total_size = job.video_size

        session_uri = job.session_uri
        offset = 0
        if session_uri:
            register_secret(session_uri)
            status = await self._query_session_status(session_uri, total_size, token)
            if status.state == ReconcileState.LIVE:
                await ctx.mark_confirmed()
                warnings = await self._maybe_set_thumbnail(job, status.platform_post_id, token)
                return UploadOutcome(
                    platform_post_id=status.platform_post_id,
                    platform_url=status.platform_url,
                    needs_processing=True,
                    warnings=warnings,
                )
            if status.state == ReconcileState.RESUMABLE and status.resume_offset is not None:
                # Always trust the server's reported offset, never local bytes_sent.
                offset = status.resume_offset
                await ctx.save_progress(offset)
            elif status.state == ReconcileState.UNKNOWN:
                if job.commit_state == CommitState.SENT:
                    raise AmbiguousCommitError(
                        "YouTube session returned 404 after commit was sent; check YouTube Studio."
                    )
                session_uri = None

        if not session_uri:
            session_uri = await self._init_session(job, token, ctx)
            offset = 0

        client = self._get_client()
        ranges = plan_youtube(total_size, job.chunk_size_mb)
        # Re-slice from server offset so chunks remain contiguous and 256 KiB aligned.
        pending_ranges = [
            (max(start, offset), end) for start, end in ranges if end > offset
        ]

        video_id: str | None = None
        for idx, (start, end) in enumerate(pending_ranges):
            is_final = end == total_size
            if is_final:
                if job.options.get("native_schedule"):
                    self._check_publish_at(job)
                # Persist commit_state='sent' BEFORE sending the final chunk.
                await ctx.mark_commit_sent()

            content_len = end - start
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Length": str(content_len),
                "Content-Range": f"bytes {start}-{end - 1}/{total_size}",
                "Content-Type": "video/mp4",
            }
            try:
                resp = await client.put(
                    session_uri,
                    headers=headers,
                    content=iter_file_range(job.video_path, start, end, buffer_size=MIB),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if is_final:
                    raise AmbiguousCommitError(
                        f"Connection lost on final YouTube chunk ({exc}); must reconcile."
                    ) from exc
                raise TransientError(f"Connection lost sending YouTube chunk: {exc}") from exc

            if resp.status_code in {200, 201}:
                await ctx.save_progress(total_size)
                await ctx.mark_confirmed()
                data = resp.json()
                video_id = str(data.get("id") or "")
                break

            if resp.status_code == 308:
                next_offset = parse_range_header(resp.headers.get("Range"))
                if next_offset <= start and is_final:
                    raise AmbiguousCommitError(
                        "YouTube returned 308 without advancing past final chunk."
                    )
                if next_offset < end:
                    # Partial acceptance: stop inner loop and re-upload from next_offset next try.
                    await ctx.save_progress(next_offset)
                    raise TransientError(
                        f"YouTube accepted partial chunk (offset {next_offset}/{total_size}); "
                        "will resume."
                    )
                await ctx.save_progress(next_offset)
                continue

            if resp.status_code == 401:
                raise AuthError("YouTube token rejected mid-upload.")

            if resp.status_code == 404:
                if is_final:
                    raise AmbiguousCommitError("YouTube session expired (404) on final chunk.")
                raise TransientError("YouTube session expired (404) before final chunk.")

            if resp.status_code >= 500 or resp.status_code == 429:
                if is_final:
                    raise AmbiguousCommitError(
                        f"YouTube returned HTTP {resp.status_code} on final chunk; must reconcile."
                    )
                raise TransientError(
                    f"YouTube chunk failed (HTTP {resp.status_code}, chunk {idx + 1}).",
                    retry_after_seconds=parse_retry_after(
                        resp.headers.get("Retry-After"), now=self._clock.now()
                    ),
                )

            reason, msg = _extract_google_error(resp)
            if reason in {"quotaExceeded", "uploadLimitExceeded"}:
                raise QuotaError(
                    f"YouTube quota exceeded ({reason}): {msg}",
                    retry_at=next_pacific_midnight_utc(self._clock.now()),
                    code=reason,
                )
            raise PermanentError(f"YouTube upload failed ({reason}): {msg}")

        if not video_id:
            raise AmbiguousCommitError("YouTube upload finished without returning a video ID.")

        warnings = await self._maybe_set_thumbnail(job, video_id, token)
        return UploadOutcome(
            platform_post_id=video_id,
            platform_url=f"https://www.youtube.com/watch?v={video_id}",
            needs_processing=True,
            warnings=warnings,
        )

    async def _maybe_set_thumbnail(
        self,
        job: UploadJob,
        video_id: str | None,
        token: str,
        *,
        after_processing: bool = False,
    ) -> list[Issue]:
        if not video_id or job.thumbnail_path is None or not job.thumbnail_path.is_file():
            return []
        # For likely Shorts, defer thumbnail until processing completes.
        if not after_processing and job.options.get("likely_short"):
            return []
        client = self._get_client()
        suffix = job.thumbnail_path.suffix.lower()
        mime = "image/png" if suffix == ".png" else "image/jpeg"
        try:
            resp = await client.post(
                f"{self._upload_base}/upload/youtube/v3/thumbnails/set",
                params={"videoId": video_id, "uploadType": "media"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": mime,
                    "Content-Length": str(job.thumbnail_path.stat().st_size),
                },
                content=iter_file_range(
                    job.thumbnail_path,
                    0,
                    job.thumbnail_path.stat().st_size,
                    buffer_size=MIB,
                ),
            )
            if resp.status_code not in {200, 201}:
                reason, msg = _extract_google_error(resp)
                return [
                    Issue(
                        level=IssueLevel.WARNING,
                        code="yt_thumbnail_failed",
                        message=(
                            f"Video uploaded, but custom thumbnail failed ({reason}): {msg}. "
                            "Never re-uploading video."
                        ),
                    )
                ]
        except Exception as exc:
            return [
                Issue(
                    level=IssueLevel.WARNING,
                    code="yt_thumbnail_failed",
                    message=f"Video uploaded, but custom thumbnail failed: {exc}.",
                )
            ]
        return []

    async def poll(self, job: UploadJob) -> PollOutcome:
        if not job.session_ref:
            return PollOutcome(
                status="failed",
                message="Missing YouTube video_id for status polling.",
            )
        token = await self.get_valid_access_token(job.account_id)
        client = self._get_client()
        resp = await client.get(
            f"{self._api_base}/youtube/v3/videos",
            params={"part": "status,processingDetails", "id": job.session_ref},
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 401:
            raise AuthError("YouTube token rejected during processing poll.")
        if resp.status_code >= 500 or resp.status_code == 429:
            raise TransientError(f"YouTube status poll failed (HTTP {resp.status_code}).")
        if resp.status_code != 200:
            reason, msg = _extract_google_error(resp)
            raise PermanentError(f"YouTube status poll error ({reason}): {msg}")

        items = resp.json().get("items") or []
        if not items:
            return PollOutcome(
                status="processing",
                platform_post_id=job.session_ref,
                message="Video not yet visible in YouTube status API.",
            )
        item = items[0]
        proc = item.get("processingDetails") or {}
        upload_status = str((item.get("status") or {}).get("uploadStatus") or "")
        proc_status = str(proc.get("processingStatus") or "")
        url = f"https://www.youtube.com/watch?v={job.session_ref}"

        if proc_status == "failed" or upload_status in {"failed", "rejected"}:
            return PollOutcome(
                status="failed",
                platform_post_id=job.session_ref,
                platform_url=url,
                message=f"YouTube rejected/failed processing ({proc_status or upload_status}).",
            )
        if proc_status == "succeeded" or upload_status == "processed":
            warnings = (
                await self._maybe_set_thumbnail(
                    job, job.session_ref, token, after_processing=True
                )
                if job.options.get("likely_short")
                else []
            )
            return PollOutcome(
                status="published",
                platform_post_id=job.session_ref,
                platform_url=url,
                published_at=format_utc(self._clock.now()),
                message="YouTube processing complete.",
                warnings=warnings,
            )
        return PollOutcome(
            status="processing",
            platform_post_id=job.session_ref,
            platform_url=url,
            message=f"Processing ({proc_status or upload_status or 'in_progress'}).",
        )

    async def reconcile(self, job: UploadJob) -> ReconcileOutcome:
        if not job.session_uri:
            return ReconcileOutcome(
                state=(
                    ReconcileState.UNKNOWN
                    if job.commit_state == CommitState.SENT
                    else ReconcileState.NOT_COMMITTED
                ),
                message="No saved YouTube resumable session URI.",
            )
        register_secret(job.session_uri)
        token = await self.get_valid_access_token(job.account_id)
        outcome = await self._query_session_status(job.session_uri, job.video_size, token)
        if outcome.state == ReconcileState.UNKNOWN and job.commit_state != CommitState.SENT:
            return ReconcileOutcome(
                state=ReconcileState.NOT_COMMITTED,
                message="Expired YouTube session before commit; safe to start a new session.",
            )
        return outcome
