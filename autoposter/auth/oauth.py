"""OAuth state store, PKCE helpers (S256 base64url and TikTok hex), and callback server."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import html
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse

from autoposter.core.schedule import Clock, SystemClock
from autoposter.logging_setup import register_secret

STATE_TTL_SECONDS = 600


class OAuthStateError(ValueError):
    """Raised when an OAuth state token is invalid, expired, or reused."""


@dataclass(frozen=True, slots=True)
class PendingOAuth:
    platform: str
    code_verifier: str
    redirect_uri: str
    expires_at: datetime


def generate_pkce_verifier(length: int = 64) -> str:
    """Return an RFC 7636 PKCE verifier (43..128 unreserved chars)."""
    if not (43 <= length <= 128):
        raise ValueError("PKCE verifier length must be between 43 and 128.")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def pkce_challenge_s256(verifier: str) -> str:
    """Standard RFC 7636 S256 challenge (base64url without padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_challenge_tiktok_hex(verifier: str) -> str:
    """TikTok Login Kit Desktop quirk: SHA-256 hex digest (NOT base64url)."""
    return hashlib.sha256(verifier.encode("ascii")).hexdigest()


class OAuthStateManager:
    """Single-use, 10-minute in-memory OAuth state tracker."""

    def __init__(self, clock: Clock | None = None, ttl_seconds: int = STATE_TTL_SECONDS) -> None:
        self._clock = clock or SystemClock()
        self._ttl = timedelta(seconds=ttl_seconds)
        self._pending: dict[str, PendingOAuth] = {}

    def issue(self, platform: str, redirect_uri: str) -> tuple[str, PendingOAuth]:
        self._purge_expired()
        state = secrets.token_urlsafe(32)
        pending = PendingOAuth(
            platform=platform,
            code_verifier=generate_pkce_verifier(),
            redirect_uri=redirect_uri,
            expires_at=self._clock.now() + self._ttl,
        )
        self._pending[state] = pending
        return state, pending

    def consume(self, state: str, expected_platform: str) -> PendingOAuth:
        self._purge_expired()
        pending = self._pending.pop(state, None)
        if pending is None:
            raise OAuthStateError("OAuth state is invalid, expired, or was already used.")
        if pending.platform != expected_platform:
            raise OAuthStateError(
                f"OAuth state platform mismatch (expected {expected_platform}, "
                f"got {pending.platform})."
            )
        return pending

    def _purge_expired(self) -> None:
        now = self._clock.now()
        expired = [k for k, v in self._pending.items() if v.expires_at <= now]
        for key in expired:
            del self._pending[key]


class QueryStrippingAccessFilter(logging.Filter):
    """Strip query strings (e.g. OAuth ?code=...&state=...) from uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args_list = list(record.args)
            target = args_list[2]
            if isinstance(target, str) and "?" in target:
                args_list[2] = target.split("?", 1)[0] + "?[REDACTED]"
                record.args = tuple(args_list)
        return True


def create_oauth_callback_app(
    state_manager: OAuthStateManager,
    on_code: asyncio.Future[tuple[str, PendingOAuth]],
    *,
    platform: str,
) -> FastAPI:
    """Minimal loopback FastAPI app serving /oauth/{platform}/callback."""
    app = FastAPI(title="Autoposter OAuth Callback", docs_url=None, redoc_url=None)

    @app.get(f"/oauth/{platform}/callback", response_class=HTMLResponse)
    async def oauth_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
        error_description: str | None = Query(default=None),
    ) -> HTMLResponse:
        if code:
            register_secret(code)
        if error:
            safe_err = html.escape(error_description or error)
            if not on_code.done():
                on_code.set_exception(RuntimeError(f"OAuth denied: {error_description or error}"))
            return HTMLResponse(
                f"<h2>Authorization failed</h2><p>{safe_err}</p>"
                "<p>You can close this window.</p>",
                status_code=400,
            )
        if not code or not state:
            return HTMLResponse(
                "<h2>Missing code or state</h2><p>Please restart login from the app.</p>",
                status_code=400,
            )
        try:
            pending = state_manager.consume(state, platform)
        except OAuthStateError as exc:
            return HTMLResponse(
                f"<h2>Invalid OAuth state</h2><p>{html.escape(str(exc))}</p>",
                status_code=400,
            )
        if not on_code.done():
            on_code.set_result((code, pending))
        return HTMLResponse(
            "<h2>Login received</h2>"
            "<p>Authorization succeeded. You may close this browser tab "
            "and return to Autoposter.</p>"
        )

    return app


def silence_uvicorn_access_query_strings() -> None:
    """Attach query-stripping filter to uvicorn.access logger."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, QueryStrippingAccessFilter) for f in logger.filters):
        logger.addFilter(QueryStrippingAccessFilter())


async def wait_for_oauth_callback(
    *,
    platform: str,
    host: str,
    port: int,
    state_manager: OAuthStateManager,
    auth_url: str,
    timeout_seconds: float = 180.0,
) -> tuple[str, PendingOAuth]:
    """Run a temporary loopback callback server, open browser, and await code."""
    import webbrowser

    import uvicorn

    loop = asyncio.get_running_loop()
    result_future: asyncio.Future[tuple[str, PendingOAuth]] = loop.create_future()
    app = create_oauth_callback_app(state_manager, result_future, platform=platform)
    silence_uvicorn_access_query_strings()

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    try:
        # Give uvicorn a moment to bind the socket before launching the browser.
        await asyncio.sleep(0.2)
        print(f"Open this URL in your browser to authorize {platform}:\n{auth_url}\n")
        with contextlib.suppress(Exception):
            webbrowser.open(auth_url)
        return await asyncio.wait_for(result_future, timeout=timeout_seconds)
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=5.0)
        except Exception:
            serve_task.cancel()


def build_error_message(payload: dict[str, Any], default: str) -> str:
    err = payload.get("error_description") or payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or default)
    return str(err) if err else default
