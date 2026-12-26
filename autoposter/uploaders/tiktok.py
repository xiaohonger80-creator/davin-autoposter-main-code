"""TikTok Content Posting API v2 adapter (Desktop hex PKCE, draft inbox, direct post)."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from autoposter.auth.oauth import pkce_challenge_tiktok_hex
from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings
from autoposter.core.models import (
    CommitState,
    Issue,
    MediaInfo,
    PauseReason,
    Platform,
    Sidecar,
    TikTokMode,
    UploadJob,
    UploadPlan,
)
from autoposter.core.retry import next_rolling_24h_utc, parse_retry_after
from autoposter.core.safety import assert_not_public_in_safe_mode
from autoposter.core.schedule import Clock, SystemClock, format_utc
from autoposter.logging_setup import register_secret
from autoposter.media.rules import validate_tiktok
from autoposter.media.stream import MIB, iter_file_range, plan_tiktok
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
# TikTok Content Posting API v2 constants (checked 2026-12-26)
# Docs:
#   https://developers.tiktok.com/doc/content-posting-api-reference-upload-video
#   https://developers.tiktok.com/doc/content-posting-api-reference-direct-post
#   https://developers.tiktok.com/doc/content-posting-api-reference-send-video-file
#   https://developers.tiktok.com/doc/content-posting-api-reference-get-video-status
#   https://developers.tiktok.com/doc/login-kit-desktop
#   https://developers.tiktok.com/doc/content-sharing-guidelines
# ---------------------------------------------------------------------------
TIKTOK_CHECKED_DATE = "2026-12-26"
TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_DEFAULT_API_BASE = "https://open.tiktokapis.com"
TIKTOK_DRAFT_SCOPES = ("user.info.basic", "video.upload")
TIKTOK_DIRECT_SCOPE = "video.publish"
TIKTOK_PENDING_DRAFT_BUCKET = "tiktok.pending_draft"
TIKTOK_PENDING_DRAFT_24H_LIMIT = 5
_RANGE_RE = re.compile(r"bytes=(\d+)-(\d+)", re.IGNORECASE)


def build_tiktok_auth_url(
    *,
    client_key: str,
    redirect_uri: str,
    state: str,
    code_verifier: str,
    include_direct_post: bool = False,
    auth_url: str = TIKTOK_AUTH_URL,
) -> str:
    """Build TikTok Desktop Login Kit auth URL using HEX SHA-256 PKCE."""
    scopes = list(TIKTOK_DRAFT_SCOPES)
    if include_direct_post:
        scopes.append(TIKTOK_DIRECT_SCOPE)
    params = {
        "client_key": client_key,
        "response_type": "code",
        "scope": ",".join(scopes),
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce_challenge_tiktok_hex(code_verifier),
        "code_challenge_method": "S256",
    }
    return f"{auth_url}?{urlencode(params)}"


def _check_tiktok_error(payload: dict[str, Any], *, now: Any) -> tuple[str, str] | None:
    """Extract TikTok error even when HTTP status is 200."""
    err = payload.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "")
        if code and code != "ok":
            return code, str(err.get("message") or code)
    elif isinstance(err, str) and err and err != "ok":
        return err, str(payload.get("error_description") or err)
    return None


def _parse_416_offset(header_value: str | None) -> int:
    if not header_value:
        return 0
    match = _RANGE_RE.search(header_value)
    if not match:
        return 0
    return int(match.group(2)) + 1


class TikTokUploader(BaseUploader):
    """Official TikTok Content Posting API v2 uploader (draft-first)."""

    platform: ClassVar[Platform] = Platform.TIKTOK

    def __init__(
        self,
        settings: Settings,
        token_store: TokenStore,
        *,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
        usage_counter: Callable[[Platform, int, str, str], tuple[int, str | None]] | None = None,
        api_base_url: str = TIKTOK_DEFAULT_API_BASE,
    ) -> None:
        self._settings = settings
        self._tokens = token_store
        self._clock = clock or SystemClock()
        self._client = client
        self._owns_client = client is None
        self._usage_counter = usage_counter
        self._api_base = api_base_url.rstrip("/")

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
        if not self._settings.tiktok_client_key or not self._settings.tiktok_client_secret:
            raise AuthError("TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET must be set in .env.")
        register_secret(code)
        client = self._get_client()
        resp = await client.post(
            f"{self._api_base}/v2/oauth/token/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": self._settings.tiktok_client_key,
                "client_secret": self._settings.tiktok_client_secret.get_secret_value(),
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
        )
        data = resp.json()
        err = _check_tiktok_error(data, now=self._clock.now())
        if resp.status_code != 200 or err is not None:
            code_name, msg = err or (f"http_{resp.status_code}", resp.text[:200])
            raise AuthError(f"TikTok OAuth exchange failed ({code_name}): {msg}")

        access_tok = str(data["access_token"])
        refresh_tok = str(data.get("refresh_token") or "")
        register_secret(access_tok)
        if refresh_tok:
            register_secret(refresh_tok)
        now = self._clock.now()
        exp_in = data.get("expires_in")
        ref_exp_in = data.get("refresh_expires_in")
        return {
            "open_id": str(data["open_id"]),
            "display_name": str(data["open_id"]),
            "access_token": access_tok,
            "refresh_token": refresh_tok or None,
            "scopes": str(data.get("scope") or ""),
            "access_expires_at": (
                format_utc(now + timedelta(seconds=int(exp_in)))
                if isinstance(exp_in, (int, float))
                else None
            ),
            "refresh_expires_at": (
                format_utc(now + timedelta(seconds=int(ref_exp_in)))
                if isinstance(ref_exp_in, (int, float))
                else None
            ),
        }

    async def get_valid_access_token(
        self,
        account_id: int,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Rotate TikTok tokens under per-account lock; persist BEFORE returning."""
        lock = self._tokens.lock_for_account(account_id)
        async with lock:
            stored = self._tokens.get_token(account_id, "user")
            if stored is None:
                raise AuthError(
                    "TikTok account is not connected. Run: python -m autoposter auth tiktok"
                )
            now = self._clock.now()
            if not force_refresh and not stored.is_access_expired(now):
                return stored.access_token
            if not stored.refresh_token:
                raise AuthError("TikTok refresh token missing. Reconnect the account.")
            if not self._settings.tiktok_client_key or not self._settings.tiktok_client_secret:
                raise AuthError("TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET missing in .env.")

            client = self._get_client()
            try:
                resp = await client.post(
                    f"{self._api_base}/v2/oauth/token/",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data={
                        "client_key": self._settings.tiktok_client_key,
                        "client_secret": self._settings.tiktok_client_secret.get_secret_value(),
                        "grant_type": "refresh_token",
                        "refresh_token": stored.refresh_token,
                    },
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise TransientError(f"Network error refreshing TikTok token: {exc}") from exc

            try:
                data = resp.json()
            except ValueError as exc:
                raise TransientError(f"Invalid JSON from TikTok refresh: {exc}") from exc
            err = _check_tiktok_error(data, now=now)
            if resp.status_code != 200 or err is not None:
                code_name, msg = err or (f"http_{resp.status_code}", f"HTTP {resp.status_code}")
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise TransientError(f"TikTok token refresh failed ({code_name}): {msg}")
                raise AuthError(f"TikTok token refresh rejected ({code_name}): {msg}")

            new_access = str(data["access_token"])
            new_refresh = str(data["refresh_token"])
            register_secret(new_access)
            register_secret(new_refresh)
            exp_in = data.get("expires_in")
            ref_exp_in = data.get("refresh_expires_in")
            # Persist rotated refresh token atomically BEFORE using the new access token.
            self._tokens.save_token(
                account_id=account_id,
                kind="user",
                access_token=new_access,
                refresh_token=new_refresh,
                scopes=str(data.get("scope") or stored.scopes),
                access_expires_at=(
                    format_utc(now + timedelta(seconds=int(exp_in)))
                    if isinstance(exp_in, (int, float))
                    else None
                ),
                refresh_expires_at=(
                    format_utc(now + timedelta(seconds=int(ref_exp_in)))
                    if isinstance(ref_exp_in, (int, float))
                    else None
                ),
                now_utc=format_utc(now),
            )
            return new_access

    def _raise_for_api_error(self, code: str, msg: str, *, context: str) -> None:
        if code == "spam_risk_too_many_pending_share":
            now = self._clock.now()
            raise QuotaError(
                f"{context}: TikTok pending draft cap reached (max 5 per 24h). "
                "Finish or delete drafts in your TikTok app inbox.",
                retry_at=format_utc(now + timedelta(hours=1)),
                code=code,
            )
        if code in {"access_token_invalid", "token_expired", "scope_not_authorized"}:
            raise AuthError(f"{context}: TikTok auth error ({code}): {msg}")
        if code in {"rate_limit_exceeded", "internal_error"}:
            raise TransientError(f"{context}: TikTok transient error ({code}): {msg}", code=code)
        raise PermanentError(f"{context}: TikTok error ({code}): {msg}", code=code)

    async def query_creator_info(self, account_id: int) -> dict[str, Any]:
        token = await self.get_valid_access_token(account_id)
        client = self._get_client()
        resp = await client.post(
            f"{self._api_base}/v2/post/publish/creator_info/query/",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={},
        )
        data = resp.json()
        err = _check_tiktok_error(data, now=self._clock.now())
        if resp.status_code != 200 or err is not None:
            code, msg = err or (f"http_{resp.status_code}", f"HTTP {resp.status_code}")
            self._raise_for_api_error(code, msg, context="creator_info")
        return dict(data.get("data") or {})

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
                    "tiktok": {
                        "account": job.options.get("account"),
                        "mode": job.options.get("mode", "draft"),
                        "caption": job.options.get("caption"),
                    }
                },
            }
        )
        assert sidecar.targets.tiktok is not None
        return validate_tiktok(sidecar, sidecar.targets.tiktok, media, self._settings)

    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan:
        return build_offline_plan(job, media, issues=self.validate(job, media))

    async def preflight(self, job: UploadJob) -> None:
        assert_not_public_in_safe_mode(
            Platform.TIKTOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        await self.get_valid_access_token(job.account_id)
        mode = TikTokMode(job.options.get("mode", TikTokMode.DRAFT.value))
        if mode == TikTokMode.DRAFT and self._usage_counter is not None:
            now = self._clock.now()
            since_utc = format_utc(now - timedelta(hours=24))
            used, oldest = self._usage_counter(
                Platform.TIKTOK, job.account_id, TIKTOK_PENDING_DRAFT_BUCKET, since_utc
            )
            if used >= TIKTOK_PENDING_DRAFT_24H_LIMIT and oldest is not None:
                raise QuotaError(
                    f"TikTok pending draft soft cap reached "
                    f"({used}/{TIKTOK_PENDING_DRAFT_24H_LIMIT} in 24h). "
                    "Finish drafts in the TikTok app first.",
                    retry_at=next_rolling_24h_utc(oldest, now),
                    code="spam_risk_too_many_pending_share",
                )
        if mode == TikTokMode.DIRECT:
            if not self._settings.tiktok_direct_post_enabled:
                raise PermanentError(
                    "TikTok Direct Post is disabled (TIKTOK_DIRECT_POST_ENABLED=false). "
                    "Use draft mode to deliver to your TikTok inbox."
                )
            if not job.options.get("direct_consent_accepted"):
                raise PermanentError(
                    "TikTok Direct Post requires explicit UI consent before publishing."
                )
            await self.query_creator_info(job.account_id)

    async def _init_upload(
        self,
        job: UploadJob,
        token: str,
        step: int,
        count: int,
        ctx: UploadContext,
    ) -> tuple[str, str]:
        mode = TikTokMode(job.options.get("mode", TikTokMode.DRAFT.value))
        client = self._get_client()
        source_info = {
            "source": "FILE_UPLOAD",
            "video_size": job.video_size,
            "chunk_size": step,
            "total_chunk_count": count,
        }
        if mode == TikTokMode.DRAFT:
            endpoint = f"{self._api_base}/v2/post/publish/inbox/video/init/"
            # Draft endpoint intentionally carries NO caption field.
            payload: dict[str, Any] = {"source_info": source_info}
        else:
            assert_not_public_in_safe_mode(
                Platform.TIKTOK, job.effective_privacy, safe_mode=job.safe_mode
            )
            privacy_choice = str(job.options.get("direct_privacy_level") or job.effective_privacy)
            assert_not_public_in_safe_mode(
                Platform.TIKTOK, privacy_choice, safe_mode=job.safe_mode
            )
            branded = bool(job.options.get("brand_content_toggle", False))
            if branded and privacy_choice == "SELF_ONLY":
                raise PermanentError(
                    "TikTok forbids Branded content with SELF_ONLY (private) visibility."
                )
            endpoint = f"{self._api_base}/v2/post/publish/video/init/"
            caption = (
                job.options.get("caption")
                if job.options.get("caption") is not None
                else job.title
            )
            payload = {
                "post_info": {
                    "title": str(caption),
                    "privacy_level": privacy_choice,
                    "disable_duet": not bool(job.options.get("allow_duet", False)),
                    "disable_stitch": not bool(job.options.get("allow_stitch", False)),
                    "disable_comment": not bool(job.options.get("allow_comment", False)),
                    "brand_content_toggle": branded,
                    "brand_organic_toggle": bool(job.options.get("brand_organic_toggle", False)),
                    "is_aigc": bool(job.ai_generated),
                },
                "source_info": source_info,
            }

        try:
            resp = await client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json=payload,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientError(f"Network error initializing TikTok upload: {exc}") from exc

        try:
            body = resp.json()
        except ValueError as exc:
            raise TransientError(f"Invalid JSON from TikTok init: {exc}") from exc
        err = _check_tiktok_error(body, now=self._clock.now())
        if resp.status_code != 200 or err is not None:
            code, msg = err or (f"http_{resp.status_code}", f"HTTP {resp.status_code}")
            self._raise_for_api_error(code, msg, context="TikTok init")

        data = body.get("data") or {}
        publish_id = str(data["publish_id"])
        upload_url = str(data["upload_url"])
        register_secret(upload_url)
        expires_at = format_utc(self._clock.now() + timedelta(hours=1))
        await ctx.save_session(
            session_ref=publish_id,
            session_uri=upload_url,
            session_expires_at=expires_at,
        )
        return publish_id, upload_url

    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        assert_not_public_in_safe_mode(
            Platform.TIKTOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        token = await self.get_valid_access_token(job.account_id)
        step, count, ranges = plan_tiktok(job.video_size, job.chunk_size_mb)
        mode = TikTokMode(job.options.get("mode", TikTokMode.DRAFT.value))

        publish_id = job.session_ref
        upload_url = job.session_uri
        if not publish_id or not upload_url:
            publish_id, upload_url = await self._init_upload(job, token, step, count, ctx)
        else:
            register_secret(upload_url)

        client = self._get_client()
        idx = 0
        while idx < len(ranges):
            start, end = ranges[idx]
            is_final = idx == len(ranges) - 1
            if is_final:
                await ctx.mark_commit_sent()
            headers = {
                "Content-Type": "video/mp4",
                "Content-Length": str(end - start),
                "Content-Range": f"bytes {start}-{end - 1}/{job.video_size}",
            }
            try:
                resp = await client.put(
                    upload_url,
                    headers=headers,
                    content=iter_file_range(job.video_path, start, end, buffer_size=MIB),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if is_final:
                    raise AmbiguousCommitError(
                        f"Lost reply on final TikTok chunk ({exc}); must reconcile publish_id."
                    ) from exc
                raise TransientError(f"Connection lost sending TikTok chunk: {exc}") from exc

            if resp.status_code == 206:
                await ctx.save_progress(end)
                idx += 1
                continue
            if resp.status_code == 201:
                await ctx.save_progress(job.video_size)
                await ctx.mark_confirmed()
                break
            if resp.status_code == 416:
                server_offset = _parse_416_offset(resp.headers.get("Range"))
                await ctx.save_progress(server_offset)
                # Rebuild pending range starting from server_offset while preserving final chunk.
                remaining_end = ranges[idx][1]
                if server_offset < remaining_end:
                    ranges[idx] = (server_offset, remaining_end)
                    continue
                idx += 1
                continue
            if resp.status_code == 403:
                if is_final and job.commit_state == CommitState.SENT:
                    raise AmbiguousCommitError(
                        "TikTok upload URL returned 403 on final chunk; reconcile publish_id."
                    )
                # Pre-commit upload URL expired (1-hour lifetime): safe to init a fresh upload.
                publish_id, upload_url = await self._init_upload(job, token, step, count, ctx)
                idx = 0
                continue
            if resp.status_code >= 500 or resp.status_code == 429:
                if is_final:
                    raise AmbiguousCommitError(
                        f"TikTok final chunk returned HTTP {resp.status_code}; must reconcile."
                    )
                raise TransientError(
                    f"TikTok chunk failed (HTTP {resp.status_code}).",
                    retry_after_seconds=parse_retry_after(
                        resp.headers.get("Retry-After"), now=self._clock.now()
                    ),
                )
            raise PermanentError(
                f"TikTok chunk rejected (HTTP {resp.status_code}): {resp.text[:200]}"
            )

        if mode == TikTokMode.DRAFT:
            await ctx.record_usage(TIKTOK_PENDING_DRAFT_BUCKET, 1)
            return UploadOutcome(
                platform_post_id=publish_id,
                needs_processing=False,
                pause_reason=PauseReason.TIKTOK_FINISH_IN_APP.value,
            )
        return UploadOutcome(platform_post_id=publish_id, needs_processing=True)

    async def _fetch_status(self, publish_id: str, account_id: int) -> dict[str, Any]:
        token = await self.get_valid_access_token(account_id)
        client = self._get_client()
        resp = await client.post(
            f"{self._api_base}/v2/post/publish/status/fetch/",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={"publish_id": publish_id},
        )
        data = resp.json()
        err = _check_tiktok_error(data, now=self._clock.now())
        if resp.status_code != 200 or err is not None:
            code, msg = err or (f"http_{resp.status_code}", f"HTTP {resp.status_code}")
            self._raise_for_api_error(code, msg, context="TikTok status fetch")
        return dict(data.get("data") or {})

    async def poll(self, job: UploadJob) -> PollOutcome:
        if not job.session_ref:
            return PollOutcome(status="failed", message="Missing TikTok publish_id for polling.")
        data = await self._fetch_status(job.session_ref, job.account_id)
        status = str(data.get("status") or "")
        if status == "SEND_TO_USER_INBOX":
            return PollOutcome(
                status="paused_user_action",
                platform_post_id=job.session_ref,
                pause_reason=PauseReason.TIKTOK_FINISH_IN_APP.value,
                message="Draft is in your TikTok inbox. Paste the caption and publish in the app.",
            )
        if status == "PUBLISH_COMPLETE":
            public_ids = data.get("publicaly_available_post_id") or []
            post_id = str(public_ids[0]) if public_ids else job.session_ref
            return PollOutcome(
                status="published",
                platform_post_id=post_id,
                published_at=format_utc(self._clock.now()),
                message="TikTok reported PUBLISH_COMPLETE.",
            )
        if status == "FAILED":
            return PollOutcome(
                status="failed",
                platform_post_id=job.session_ref,
                message=f"TikTok failed: {data.get('fail_reason') or 'unknown'}",
            )
        return PollOutcome(
            status="processing",
            platform_post_id=job.session_ref,
            message=f"TikTok status: {status or 'PROCESSING'}",
        )

    async def reconcile(self, job: UploadJob) -> ReconcileOutcome:
        if not job.session_ref:
            return ReconcileOutcome(
                state=(
                    ReconcileState.UNKNOWN
                    if job.commit_state == CommitState.SENT
                    else ReconcileState.NOT_COMMITTED
                ),
                message="No TikTok publish_id saved.",
            )
        try:
            data = await self._fetch_status(job.session_ref, job.account_id)
        except Exception as exc:
            return ReconcileOutcome(
                state=ReconcileState.UNKNOWN,
                message=f"Could not fetch TikTok status: {exc}",
            )
        status = str(data.get("status") or "")
        if status in {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"}:
            return ReconcileOutcome(
                state=ReconcileState.LIVE,
                platform_post_id=job.session_ref,
                published_at=(
                    format_utc(self._clock.now()) if status == "PUBLISH_COMPLETE" else None
                ),
                message=f"TikTok status reconciled: {status}.",
            )
        if status == "FAILED":
            return ReconcileOutcome(
                state=ReconcileState.NOT_COMMITTED,
                message=f"TikTok reported FAILED ({data.get('fail_reason') or 'unknown'}).",
            )
        return ReconcileOutcome(
            state=ReconcileState.UNKNOWN,
            message=f"TikTok publish status is still {status or 'UNKNOWN'}.",
        )
