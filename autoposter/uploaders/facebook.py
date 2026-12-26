"""Facebook Pages Graph API adapter (Reels, Page Video, OAuth, Token Import, Reconcile)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any, ClassVar
from urllib.parse import urlencode, urlparse

import httpx

from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings
from autoposter.core.models import (
    CommitState,
    FacebookMode,
    Issue,
    IssueLevel,
    MediaInfo,
    Platform,
    Sidecar,
    UploadJob,
    UploadPlan,
)
from autoposter.core.retry import next_rolling_24h_utc, parse_retry_after
from autoposter.core.safety import assert_not_public_in_safe_mode
from autoposter.core.schedule import Clock, SystemClock, format_utc
from autoposter.logging_setup import register_secret
from autoposter.media.rules import validate_facebook
from autoposter.media.stream import MIB, iter_file_range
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
# Meta / Facebook Pages Graph API constants (checked 2026-12-26)
# Docs:
#   https://developers.facebook.com/docs/video-api/guides/reels-publishing
#   https://developers.facebook.com/docs/video-api/guides/publishing
#   https://developers.facebook.com/docs/graph-api/guides/upload
#   https://developers.facebook.com/docs/graph-api/changelog (latest v27.0)
# ---------------------------------------------------------------------------
FACEBOOK_CHECKED_DATE = "2026-12-26"
FACEBOOK_DEFAULT_GRAPH_BASE = "https://graph.facebook.com"
FACEBOOK_DEFAULT_VIDEO_BASE = "https://graph-video.facebook.com"
FACEBOOK_DEFAULT_DIALOG_URL = "https://www.facebook.com"
FACEBOOK_REEL_QUOTA_BUCKET = "facebook.reel_publish"
FACEBOOK_REEL_24H_LIMIT = 30
FACEBOOK_BASE_SCOPES = (
    "pages_show_list",
    "pages_read_engagement",
    "pages_manage_posts",
)
FACEBOOK_COMMENT_SCOPE = "pages_manage_engagement"
FACEBOOK_BUSINESS_SCOPE = "business_management"


def build_facebook_auth_url(
    *,
    app_id: str,
    graph_version: str,
    redirect_uri: str,
    state: str,
    include_comments: bool = False,
    include_business: bool = False,
    rerequest: bool = False,
    dialog_base: str = FACEBOOK_DEFAULT_DIALOG_URL,
) -> str:
    scopes = list(FACEBOOK_BASE_SCOPES)
    if include_comments:
        scopes.append(FACEBOOK_COMMENT_SCOPE)
    if include_business:
        scopes.append(FACEBOOK_BUSINESS_SCOPE)
    params = {
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": ",".join(scopes),
        "state": state,
    }
    if rerequest:
        params["auth_type"] = "rerequest"
    return f"{dialog_base.rstrip('/')}/{graph_version}/dialog/oauth?{urlencode(params)}"


def _extract_meta_error(resp: httpx.Response) -> tuple[int | None, str]:
    try:
        payload = resp.json()
    except ValueError:
        return None, resp.text[:300] or f"HTTP {resp.status_code}"
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        err = payload["error"]
        raw_code = err.get("code")
        code = int(raw_code) if isinstance(raw_code, (int, float)) else None
        msg = str(err.get("message") or f"HTTP {resp.status_code}")
        return code, msg
    return None, f"HTTP {resp.status_code}"


def compose_facebook_caption(
    *,
    title: str | None = None,
    description: str | None = None,
    hashtags: list[str] | None = None,
    include_title: bool = True,
) -> str:
    """Build clean UTF-8 Facebook caption from optional title, description, and hashtags."""
    parts: list[str] = []
    clean_title = (title or "").strip()
    clean_desc = (description or "").strip()
    if include_title and clean_title and not clean_desc.startswith(clean_title):
        parts.append(clean_title)
    if clean_desc:
        parts.append(clean_desc)
    combined = "\n\n".join(parts)
    if hashtags:
        tags: list[str] = []
        seen: set[str] = set()
        for raw in hashtags:
            cleaned = raw.strip().lstrip("#").strip()
            if not cleaned or cleaned.lower() in seen:
                continue
            seen.add(cleaned.lower())
            token = f"#{cleaned}"
            if token.lower() not in combined.lower():
                tags.append(token)
        if tags:
            tag_line = " ".join(tags)
            combined = f"{combined}\n\n{tag_line}" if combined else tag_line
    return combined


def _normalize_fb_url(permalink: Any, video_id: str) -> str:
    raw = str(permalink or "").strip()
    if raw.startswith("/"):
        return f"https://www.facebook.com{raw}"
    if raw.startswith(("https://", "http://")):
        return raw
    return f"https://www.facebook.com/reel/{video_id}"


def extract_bytes_transferred(uploading_phase: dict[str, Any]) -> int:
    """Read Meta's offset field supporting both `bytes_transfered` and `bytes_transferred`."""
    raw = uploading_phase.get("bytes_transfered")
    if raw is None:
        raw = uploading_phase.get("bytes_transferred")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


class FacebookUploader(BaseUploader):
    """Official Facebook Pages uploader (Reels + Page Video + Token Import)."""

    platform: ClassVar[Platform] = Platform.FACEBOOK

    def __init__(
        self,
        settings: Settings,
        token_store: TokenStore,
        *,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
        usage_counter: Callable[[Platform, int, str, str], tuple[int, str | None]] | None = None,
        graph_base_url: str = FACEBOOK_DEFAULT_GRAPH_BASE,
        video_base_url: str = FACEBOOK_DEFAULT_VIDEO_BASE,
    ) -> None:
        self._settings = settings
        self._tokens = token_store
        self._clock = clock or SystemClock()
        self._client = client
        self._owns_client = client is None
        self._usage_counter = usage_counter
        self._graph_base = graph_base_url.rstrip("/")
        self._video_base = video_base_url.rstrip("/")

    def _version(self) -> str:
        version = self._settings.meta_graph_version
        if not version:
            raise PermanentError(
                "META_GRAPH_VERSION is not set in .env (e.g. v27.0). "
                "Set it to the current Graph API version from Meta's changelog."
            )
        return version

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(connect=30.0, read=120.0, write=120.0, pool=30.0)
            self._client = httpx.AsyncClient(timeout=timeout)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def exchange_code_for_long_lived_user_token(
        self,
        *,
        code: str,
        redirect_uri: str,
    ) -> dict[str, Any]:
        """Exchange OAuth code for short-lived token, then long-lived user token."""
        if not self._settings.meta_app_id or not self._settings.meta_app_secret:
            raise AuthError("META_APP_ID and META_APP_SECRET must be set in .env.")
        register_secret(code)
        ver = self._version()
        client = self._get_client()

        short_resp = await client.get(
            f"{self._graph_base}/{ver}/oauth/access_token",
            params={
                "client_id": self._settings.meta_app_id,
                "client_secret": self._settings.meta_app_secret.get_secret_value(),
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        if short_resp.status_code != 200:
            err_code, msg = _extract_meta_error(short_resp)
            raise AuthError(f"Facebook code exchange failed ({err_code}): {msg}")
        short_tok = str(short_resp.json()["access_token"])
        register_secret(short_tok)
        return await self.exchange_long_lived_user_token(short_tok)

    async def exchange_long_lived_user_token(self, user_token: str) -> dict[str, Any]:
        if not self._settings.meta_app_id or not self._settings.meta_app_secret:
            raise AuthError("META_APP_ID and META_APP_SECRET must be set in .env.")
        register_secret(user_token)
        ver = self._version()
        client = self._get_client()
        resp = await client.get(
            f"{self._graph_base}/{ver}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": self._settings.meta_app_id,
                "client_secret": self._settings.meta_app_secret.get_secret_value(),
                "fb_exchange_token": user_token,
            },
        )
        if resp.status_code != 200:
            err_code, msg = _extract_meta_error(resp)
            raise AuthError(f"Facebook long-lived token exchange failed ({err_code}): {msg}")
        data = resp.json()
        ll_tok = str(data["access_token"])
        register_secret(ll_tok)
        expires_in = data.get("expires_in")
        expires_at = (
            format_utc(self._clock.now() + timedelta(seconds=int(expires_in)))
            if isinstance(expires_in, (int, float))
            else None
        )
        return {"access_token": ll_tok, "access_expires_at": expires_at}

    async def inspect_imported_token(self, token: str) -> dict[str, Any]:
        """Validate a manually imported Graph API Explorer token (app, scopes, expiry)."""
        if not self._settings.meta_app_id or not self._settings.meta_app_secret:
            raise AuthError("META_APP_ID and META_APP_SECRET must be set in .env.")
        register_secret(token)
        ver = self._version()
        app_id = self._settings.meta_app_id
        app_secret = self._settings.meta_app_secret.get_secret_value()
        app_token = f"{app_id}|{app_secret}"
        register_secret(app_token)
        client = self._get_client()
        resp = await client.get(
            f"{self._graph_base}/{ver}/debug_token",
            params={"input_token": token, "access_token": app_token},
        )
        if resp.status_code != 200:
            err_code, msg = _extract_meta_error(resp)
            raise AuthError(f"Facebook token inspection failed ({err_code}): {msg}")
        info = resp.json().get("data") or {}
        if not info.get("is_valid"):
            raise AuthError("Imported Facebook token is not valid or has expired.")
        if str(info.get("app_id") or "") != self._settings.meta_app_id:
            raise AuthError("Imported Facebook token belongs to a different Meta App ID.")
        scopes = [str(s) for s in (info.get("scopes") or [])]
        missing = [s for s in FACEBOOK_BASE_SCOPES if s not in scopes]
        if missing:
            raise AuthError(
                f"Imported Facebook token is missing required permissions: {', '.join(missing)}"
            )
        exp_ts = info.get("expires_at")
        expires_at: str | None = None
        if isinstance(exp_ts, (int, float)) and exp_ts > 0:
            from datetime import UTC, datetime

            expires_at = format_utc(datetime.fromtimestamp(exp_ts, tz=UTC))
        return {
            "user_id": str(info.get("user_id") or ""),
            "scopes": scopes,
            "access_expires_at": expires_at,
        }

    async def _fetch_paginated_pages(
        self,
        initial_url: str,
        user_access_token: str,
        pages: list[dict[str, str]],
        seen_ids: set[str],
    ) -> int:
        client = self._get_client()
        parsed_base = urlparse(self._graph_base)
        next_url: str | None = initial_url
        params: dict[str, str] | None = {"fields": "id,name,access_token", "limit": "100"}
        skipped_no_token = 0

        for _ in range(50):
            if not next_url:
                break
            resp = await client.get(
                next_url,
                params=params,
                headers={"Authorization": f"Bearer {user_access_token}"},
            )
            params = None  # Subsequent Meta cursor URLs already carry query parameters.
            if resp.status_code != 200:
                err_code, msg = _extract_meta_error(resp)
                raise AuthError(f"Failed to list Facebook Pages ({err_code}): {msg}")
            payload = resp.json()
            for item in payload.get("data") or []:
                pid = str(item.get("id") or "")
                tok = str(item.get("access_token") or "")
                if not pid or pid in seen_ids:
                    continue
                if not tok:
                    skipped_no_token += 1
                    continue
                seen_ids.add(pid)
                register_secret(tok)
                pages.append(
                    {
                        "page_id": pid,
                        "name": str(item.get("name") or pid),
                        "access_token": tok,
                    }
                )
            raw_next = (payload.get("paging") or {}).get("next")
            if isinstance(raw_next, str) and raw_next:
                parsed_next = urlparse(raw_next)
                if (
                    parsed_next.scheme == parsed_base.scheme
                    and parsed_next.netloc == parsed_base.netloc
                ):
                    next_url = raw_next
                    continue
            break
        return skipped_no_token

    async def list_pages(
        self, user_access_token: str, *, include_business: bool = False
    ) -> list[dict[str, str]]:
        """Fetch ALL Facebook Pages managed by the user (and Business Portfolios if enabled)."""
        ver = self._version()
        pages: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        skipped_no_token = await self._fetch_paginated_pages(
            f"{self._graph_base}/{ver}/me/accounts", user_access_token, pages, seen_ids
        )

        if include_business:
            client = self._get_client()
            biz_resp = await client.get(
                f"{self._graph_base}/{ver}/me/businesses",
                params={"fields": "id,name", "limit": "100"},
                headers={"Authorization": f"Bearer {user_access_token}"},
            )
            if biz_resp.status_code == 200:
                for biz in biz_resp.json().get("data") or []:
                    biz_id = str(biz.get("id") or "")
                    if not biz_id:
                        continue
                    for edge in ("owned_pages", "client_pages"):
                        try:
                            skipped_no_token += await self._fetch_paginated_pages(
                                f"{self._graph_base}/{ver}/{biz_id}/{edge}",
                                user_access_token,
                                pages,
                                seen_ids,
                            )
                        except AuthError:
                            continue

        if skipped_no_token:
            import logging

            logging.getLogger(__name__).warning(
                "Skipped %d Facebook Page(s) returned without a Page access_token "
                "(check Page role/permissions).",
                skipped_no_token,
            )
        if not pages:
            raise PermanentError(
                "No Facebook Pages returned by /me/accounts. "
                "Personal profiles are not supported; ensure you have full control of a Page."
            )
        return pages

    async def fetch_recent_page_videos(
        self, account_id: int, page_id: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """List recent Page videos so the user can compare needs_review jobs."""
        page_tok = self._require_token(account_id, "page")
        ver = self._version()
        client = self._get_client()
        resp = await client.get(
            f"{self._graph_base}/{ver}/{page_id}/videos",
            params={
                "fields": "id,title,description,created_time,permalink_url",
                "limit": str(limit),
            },
            headers={"Authorization": f"Bearer {page_tok}"},
        )
        if resp.status_code != 200:
            return []
        return list(resp.json().get("data") or [])

    def _require_token(self, account_id: int, kind: str) -> str:
        stored = self._tokens.get_token(account_id, kind)
        if stored is None:
            raise AuthError(
                f"Facebook {kind} token missing for account #{account_id}. "
                "Connect via: python -m autoposter auth facebook"
            )
        if stored.is_access_expired(self._clock.now(), skew_seconds=0):
            raise AuthError(
                f"Facebook {kind} token has expired. Reconnect or import a new token."
            )
        return stored.access_token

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
                    "facebook": {
                        "account": job.options.get("account"),
                        "mode": job.options.get("mode", "reel"),
                        "description": job.options.get("description"),
                        "privacy": job.options.get("privacy"),
                        "first_comment": job.options.get("first_comment"),
                    }
                },
            }
        )
        assert sidecar.targets.facebook is not None
        return validate_facebook(sidecar, sidecar.targets.facebook, media, self._settings)

    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan:
        return build_offline_plan(
            job,
            media,
            meta_graph_version=self._settings.meta_graph_version,
            issues=self.validate(job, media),
        )

    async def preflight(self, job: UploadJob) -> None:
        self._version()
        assert_not_public_in_safe_mode(
            Platform.FACEBOOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        self._require_token(job.account_id, "page")
        mode = FacebookMode(job.options.get("mode", FacebookMode.REEL.value))
        if mode == FacebookMode.VIDEO:
            self._require_token(job.account_id, "user")
        if mode == FacebookMode.REEL and self._usage_counter is not None:
            now = self._clock.now()
            since_utc = format_utc(now - timedelta(hours=24))
            used, oldest = self._usage_counter(
                Platform.FACEBOOK, job.account_id, FACEBOOK_REEL_QUOTA_BUCKET, since_utc
            )
            if used >= FACEBOOK_REEL_24H_LIMIT and oldest is not None:
                raise QuotaError(
                    f"Reached Facebook Reels rolling 24h limit ({used}/{FACEBOOK_REEL_24H_LIMIT}).",
                    retry_at=next_rolling_24h_utc(oldest, now),
                    code="facebook_reel_limit",
                )

    def _raise_for_meta_response(self, resp: httpx.Response, context: str) -> None:
        err_code, msg = _extract_meta_error(resp)
        if resp.status_code == 401 or err_code == 190:
            raise AuthError(f"{context}: Facebook token expired or invalidated ({msg}).")
        if resp.status_code == 429 or err_code in {4, 17, 32, 613}:
            raise TransientError(
                f"{context}: Facebook rate limited ({err_code}): {msg}",
                retry_after_seconds=parse_retry_after(
                    resp.headers.get("Retry-After"), now=self._clock.now()
                ),
            )
        if resp.status_code >= 500:
            raise TransientError(f"{context}: Facebook server error HTTP {resp.status_code}: {msg}")
        raise PermanentError(f"{context}: Facebook error ({err_code}): {msg}")

    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        assert_not_public_in_safe_mode(
            Platform.FACEBOOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        mode = FacebookMode(job.options.get("mode", FacebookMode.REEL.value))
        if mode == FacebookMode.REEL:
            return await self._upload_reel(job, ctx)
        return await self._upload_page_video(job, ctx)

    async def _get_reel_status(self, video_id: str, page_tok: str) -> dict[str, Any]:
        ver = self._version()
        client = self._get_client()
        resp = await client.get(
            f"{self._graph_base}/{ver}/{video_id}",
            params={"fields": "status,permalink_url"},
            headers={"Authorization": f"Bearer {page_tok}"},
        )
        if resp.status_code != 200:
            self._raise_for_meta_response(resp, "Reel status check")
        return dict(resp.json())

    async def _upload_reel(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        ver = self._version()
        page_tok = self._require_token(job.account_id, "page")
        page_id = job.account_external_id
        client = self._get_client()

        video_id = job.session_ref
        upload_url = job.session_uri
        offset = 0

        if video_id and upload_url:
            register_secret(upload_url)
            status_data = await self._get_reel_status(video_id, page_tok)
            status_obj = status_data.get("status") or {}
            uploading = status_obj.get("uploading_phase") or {}
            offset = extract_bytes_transferred(uploading)
            await ctx.save_progress(offset)
        else:
            try:
                start_resp = await client.post(
                    f"{self._graph_base}/{ver}/{page_id}/video_reels",
                    headers={"Authorization": f"Bearer {page_tok}"},
                    data={"upload_phase": "start"},
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise TransientError(
                    f"Network error starting Facebook Reel session: {exc}"
                ) from exc
            if start_resp.status_code != 200:
                self._raise_for_meta_response(start_resp, "Reel start")
            start_data = start_resp.json()
            video_id = str(start_data["video_id"])
            upload_url = str(start_data["upload_url"])
            register_secret(upload_url)
            await ctx.save_session(session_ref=video_id, session_uri=upload_url)
            offset = 0

        # Transfer remaining bytes streamed from offset.
        if offset < job.video_size:
            remaining = job.video_size - offset
            try:
                xfer_resp = await client.post(
                    upload_url,
                    headers={
                        "Authorization": f"OAuth {page_tok}",
                        "offset": str(offset),
                        "file_size": str(job.video_size),
                        "Content-Length": str(remaining),
                        "Content-Type": "application/octet-stream",
                    },
                    content=iter_file_range(
                        job.video_path, offset, job.video_size, buffer_size=MIB
                    ),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise TransientError(
                    f"Connection dropped uploading Facebook Reel bytes: {exc}"
                ) from exc
            if xfer_resp.status_code not in {200, 201}:
                self._raise_for_meta_response(xfer_resp, "Reel byte transfer")
            await ctx.save_progress(job.video_size)

        # Commit point: upload_phase=finish creates/publishes the Reel.
        assert_not_public_in_safe_mode(
            Platform.FACEBOOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        await ctx.mark_commit_sent()
        raw_desc = (
            job.options.get("description")
            if job.options.get("description") is not None
            else job.description
        )
        raw_title = (
            job.options.get("title")
            if job.options.get("title") is not None
            else None
        )
        raw_tags = (
            job.options.get("hashtags")
            if isinstance(job.options.get("hashtags"), list)
            else job.hashtags
        )
        description = compose_facebook_caption(
            title=str(raw_title) if raw_title else None,
            description=str(raw_desc) if raw_desc is not None else "",
            hashtags=[str(t) for t in raw_tags] if raw_tags else [],
            include_title=True,
        )
        try:
            finish_resp = await client.post(
                f"{self._graph_base}/{ver}/{page_id}/video_reels",
                headers={"Authorization": f"Bearer {page_tok}"},
                data={
                    "upload_phase": "finish",
                    "video_id": video_id,
                    "video_state": job.effective_privacy,
                    "description": str(description),
                    "is_ai_generated": "true" if job.ai_generated else "false",
                },
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise AmbiguousCommitError(
                f"Lost reply on Facebook Reel finish ({exc}); must reconcile."
            ) from exc
        if finish_resp.status_code >= 500:
            raise AmbiguousCommitError(
                f"Facebook Reel finish returned HTTP {finish_resp.status_code}; must reconcile."
            )
        if finish_resp.status_code != 200:
            self._raise_for_meta_response(finish_resp, "Reel finish")

        await ctx.mark_confirmed()
        await ctx.record_usage(FACEBOOK_REEL_QUOTA_BUCKET, 1)
        return UploadOutcome(
            platform_post_id=video_id,
            platform_url=f"https://www.facebook.com/reel/{video_id}",
            needs_processing=True,
        )

    async def _upload_page_video(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        ver = self._version()
        user_tok = self._require_token(job.account_id, "user")
        page_tok = self._require_token(job.account_id, "page")
        page_id = job.account_external_id
        app_id = self._settings.meta_app_id
        if not app_id:
            raise PermanentError("META_APP_ID is required for Facebook Page video uploads.")
        client = self._get_client()

        # Step 1: start resumable upload session using user token.
        try:
            init_resp = await client.post(
                f"{self._graph_base}/{ver}/{app_id}/uploads",
                headers={"Authorization": f"OAuth {user_tok}"},
                params={
                    "file_length": str(job.video_size),
                    "file_type": "video/mp4",
                    "file_name": "video.mp4",  # ASCII-safe; never put Khmer filename in HTTP params
                },
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientError(f"Network error starting Facebook video upload: {exc}") from exc
        if init_resp.status_code != 200:
            self._raise_for_meta_response(init_resp, "Video upload init")
        session_id = str(init_resp.json()["id"])
        register_secret(session_id)

        # Step 2: stream bytes to upload session.
        try:
            upload_resp = await client.post(
                f"{self._graph_base}/{ver}/{session_id}",
                headers={
                    "Authorization": f"OAuth {user_tok}",
                    "file_offset": "0",
                    "Content-Length": str(job.video_size),
                    "Content-Type": "application/octet-stream",
                },
                content=iter_file_range(job.video_path, 0, job.video_size, buffer_size=MIB),
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientError(f"Connection lost uploading Facebook video bytes: {exc}") from exc
        if upload_resp.status_code != 200:
            self._raise_for_meta_response(upload_resp, "Video upload transfer")
        file_handle = str(upload_resp.json()["h"])
        register_secret(file_handle)
        await ctx.save_progress(job.video_size)

        # Step 3 (commit point): POST /{page_id}/videos publishes using Page token.
        assert_not_public_in_safe_mode(
            Platform.FACEBOOK, job.effective_privacy, safe_mode=job.safe_mode
        )
        raw_desc = (
            job.options.get("description")
            if job.options.get("description") is not None
            else job.description
        )
        raw_title = (
            job.options.get("title")
            if job.options.get("title") is not None
            else job.title
        )
        raw_tags = (
            job.options.get("hashtags")
            if isinstance(job.options.get("hashtags"), list)
            else job.hashtags
        )
        description = compose_facebook_caption(
            title=None,
            description=str(raw_desc) if raw_desc is not None else "",
            hashtags=[str(t) for t in raw_tags] if raw_tags else [],
            include_title=False,
        )
        form: dict[str, str] = {
            "fbuploader_video_file_chunk": file_handle,
            "description": description,
        }
        if raw_title and str(raw_title).strip():
            form["title"] = str(raw_title).strip()
        if job.effective_privacy == "PUBLISHED":
            form["published"] = "true"
        else:
            form["published"] = "false"
            form["unpublished_content_type"] = "DRAFT"

        await ctx.mark_commit_sent()
        try:
            pub_resp = await client.post(
                f"{self._video_base}/{ver}/{page_id}/videos",
                headers={"Authorization": f"Bearer {page_tok}"},
                data=form,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise AmbiguousCommitError(
                f"Lost reply on Facebook Page video publish ({exc}); manual check required."
            ) from exc
        if pub_resp.status_code >= 500:
            raise AmbiguousCommitError(
                f"Facebook Page video publish returned HTTP {pub_resp.status_code}; manual check."
            )
        if pub_resp.status_code != 200:
            self._raise_for_meta_response(pub_resp, "Page video publish")

        video_id = str(pub_resp.json().get("id") or "")
        await ctx.mark_confirmed()
        return UploadOutcome(
            platform_post_id=video_id or None,
            platform_url=f"https://www.facebook.com/{page_id}/videos/{video_id}"
            if video_id
            else None,
            needs_processing=True,
        )

    async def _maybe_post_first_comment(
        self, job: UploadJob, video_id: str, page_tok: str
    ) -> list[Issue]:
        comment = job.options.get("first_comment")
        if not comment or job.effective_privacy != "PUBLISHED":
            return []
        ver = self._version()
        client = self._get_client()
        try:
            resp = await client.post(
                f"{self._graph_base}/{ver}/{video_id}/comments",
                headers={"Authorization": f"Bearer {page_tok}"},
                data={"message": str(comment)},
            )
            if resp.status_code != 200:
                code, msg = _extract_meta_error(resp)
                return [
                    Issue(
                        level=IssueLevel.WARNING,
                        code="fb_first_comment_failed",
                        message=(
                            f"Video published, but first comment failed ({code}): {msg}. "
                            "Never re-uploading video."
                        ),
                    )
                ]
        except Exception as exc:
            return [
                Issue(
                    level=IssueLevel.WARNING,
                    code="fb_first_comment_failed",
                    message=f"Video published, but first comment failed: {exc}.",
                )
            ]
        return []

    async def poll(self, job: UploadJob) -> PollOutcome:
        if not job.session_ref:
            return PollOutcome(status="failed", message="Missing Facebook video_id for polling.")
        page_tok = self._require_token(job.account_id, "page")
        data = await self._get_reel_status(job.session_ref, page_tok)
        status_obj = data.get("status") or {}
        publishing = status_obj.get("publishing_phase") or {}
        processing = status_obj.get("processing_phase") or {}
        pub_status = str(publishing.get("status") or "")
        proc_status = str(processing.get("status") or "")
        permalink = data.get("permalink_url")
        url = _normalize_fb_url(permalink, job.session_ref)

        if pub_status == "error" or proc_status == "error":
            return PollOutcome(
                status="failed",
                platform_post_id=job.session_ref,
                platform_url=url,
                message="Facebook reported an error processing or publishing this video.",
            )
        if pub_status == "complete" or (
            job.effective_privacy == "DRAFT" and proc_status == "complete"
        ):
            warnings = await self._maybe_post_first_comment(job, job.session_ref, page_tok)
            return PollOutcome(
                status="published",
                platform_post_id=job.session_ref,
                platform_url=url,
                published_at=format_utc(self._clock.now()),
                message="Facebook Reel ready.",
                warnings=warnings,
            )
        return PollOutcome(
            status="processing",
            platform_post_id=job.session_ref,
            platform_url=url,
            message=f"Processing (proc={proc_status or '-'}, pub={pub_status or '-'}).",
        )

    async def reconcile(self, job: UploadJob) -> ReconcileOutcome:
        mode = FacebookMode(job.options.get("mode", FacebookMode.REEL.value))
        # Regular Page video POST /{page_id}/videos gives no pre-commit ID to query safely.
        if mode == FacebookMode.VIDEO or not job.session_ref:
            if job.commit_state == CommitState.SENT:
                return ReconcileOutcome(
                    state=ReconcileState.UNKNOWN,
                    message=(
                        "Facebook Page video publish had no pre-commit ID; "
                        "check recent Page videos manually before reposting."
                    ),
                )
            return ReconcileOutcome(
                state=ReconcileState.NOT_COMMITTED,
                message="No Facebook session recorded before commit.",
            )

        page_tok = self._require_token(job.account_id, "page")
        data = await self._get_reel_status(job.session_ref, page_tok)
        status_obj = data.get("status") or {}
        uploading = status_obj.get("uploading_phase") or {}
        publishing = status_obj.get("publishing_phase") or {}
        pub_status = str(publishing.get("status") or "")
        upload_status = str(uploading.get("status") or "")
        permalink = data.get("permalink_url")
        url = _normalize_fb_url(permalink, job.session_ref)

        if pub_status in {"complete", "in_progress"}:
            return ReconcileOutcome(
                state=ReconcileState.LIVE,
                platform_post_id=job.session_ref,
                platform_url=url,
                published_at=format_utc(self._clock.now()) if pub_status == "complete" else None,
                message=f"Facebook Reel publishing_phase={pub_status}.",
            )
        offset = extract_bytes_transferred(uploading)
        if upload_status in {"in_progress", "not_started"} and offset < job.video_size:
            return ReconcileOutcome(
                state=ReconcileState.RESUMABLE,
                resume_offset=offset,
                message=f"Facebook Reel resumable at offset {offset}.",
            )
        if job.commit_state == CommitState.SENT:
            return ReconcileOutcome(
                state=ReconcileState.UNKNOWN,
                message=(
                    f"Uncertain Facebook Reel status (pub={pub_status}, upload={upload_status})."
                ),
            )
        return ReconcileOutcome(
            state=ReconcileState.RESUMABLE,
            resume_offset=offset,
            message=f"Facebook Reel ready to resume at offset {offset}.",
        )
