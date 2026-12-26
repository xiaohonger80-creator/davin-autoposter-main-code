"""HTTP security middleware: Host/Origin checks, custom header, API key, local CSP."""

from __future__ import annotations

import hmac
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp

from autoposter.config import Settings, is_loopback_host

STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CUSTOM_HEADER = "x-autoposter"
CUSTOM_HEADER_VALUE = "1"
LOCAL_CSP = (
    "default-src 'self'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self';"
)


def _strip_port(host_header: str) -> str:
    value = host_header.strip().lower()
    if value.startswith("["):
        # IPv6 literal like [::1]:8765
        end = value.find("]")
        return value[1:end] if end != -1 else value
    if ":" in value:
        return value.rsplit(":", 1)[0]
    return value


class SecurityMiddleware(BaseHTTPMiddleware):
    """Blocks DNS rebinding, cross-origin CSRF, and unauthenticated LAN access."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings
        self._allowed_hosts = set(settings.allowed_hosts_list)
        self._require_api_key = not is_loopback_host(settings.web_host)
        self._api_key = settings.api_key.get_secret_value() if settings.api_key else ""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        is_static = path.startswith("/static/") or path == "/" or path == "/favicon.ico"
        is_oauth_cb = path.startswith("/oauth/") and path.endswith("/callback")

        # 1. Host header check on every request (DNS rebinding defence).
        raw_host = request.headers.get("host", "")
        host_only = _strip_port(raw_host)
        if not host_only or host_only not in self._allowed_hosts:
            return JSONResponse(
                {"error": f"Forbidden Host header '{raw_host}'."},
                status_code=403,
            )

        # 2. Constant-time API key check for non-loopback binds (except static files).
        if self._require_api_key and not is_static and not is_oauth_cb:
            supplied = request.headers.get("x-api-key", "")
            if not supplied:
                auth = request.headers.get("authorization", "")
                if auth.lower().startswith("bearer "):
                    supplied = auth[7:].strip()
            if not supplied or not hmac.compare_digest(supplied, self._api_key):
                return JSONResponse({"error": "Invalid or missing API key."}, status_code=401)

        # 3. On state-changing requests, enforce same-origin + custom header.
        if request.method in STATE_CHANGING_METHODS and not is_oauth_cb:
            origin = request.headers.get("origin")
            if origin:
                parsed = urlparse(origin)
                origin_host = (parsed.hostname or "").lower()
                if origin_host not in self._allowed_hosts:
                    return JSONResponse(
                        {"error": f"Forbidden Origin '{origin}'."},
                        status_code=403,
                    )
            if request.headers.get(CUSTOM_HEADER) != CUSTOM_HEADER_VALUE:
                return JSONResponse(
                    {"error": "Missing required X-Autoposter: 1 header."},
                    status_code=403,
                )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", LOCAL_CSP)
        return response
