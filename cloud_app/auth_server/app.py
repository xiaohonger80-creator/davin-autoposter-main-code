"""FastAPI application for the HTTPS Auth Relay, Token Broker, and Admin Server."""

from __future__ import annotations

import html
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from cloud_app.auth_server.config import AuthServerSettings
from cloud_app.auth_server.db import AuthDatabase, utc_now
from cloud_app.auth_server.providers import (
    ProviderError,
    build_authorize_url,
    exchange_facebook_code,
    exchange_tiktok_code,
    exchange_youtube_code,
    fetch_all_facebook_pages,
    fetch_meta_app_roles_readonly,
    query_tiktok_creator_info,
    refresh_tiktok_token,
    refresh_youtube_token,
)
from cloud_app.auth_server.security import (
    SESSION_COOKIE_NAME,
    SlidingWindowRateLimiter,
    TokenCipher,
    hash_password,
    new_opaque_token,
    pkce_verifier,
    sanitize_telemetry_meta,
    sha256_hex,
    verify_meta_signed_request,
    verify_password,
)

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"
SUPPORTED_PLATFORMS = {"youtube", "facebook", "tiktok"}
REFRESH_SKEW_SECONDS = 120


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=100)
    client_type: str = "web"


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=128)
    client_type: str = "web"


class OAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = "web"  # "web" | "desktop"
    rerequest: bool = False


class AdminUpdateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_active: bool | None = None
    daily_quota: int | None = Field(default=None, ge=1, le=1000)
    role: str | None = None


class OnboardingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    platform: str
    platform_handle: str = ""
    status: str = "pending"
    note: str = ""


class OnboardingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str | None = None
    note: str | None = None


class TelemetryEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str
    event_name: str = Field(min_length=1, max_length=80)
    meta: dict[str, Any] = Field(default_factory=dict)


TELEMETRY_CATEGORIES = {"ui_click", "job", "file_integrity", "security"}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if forwarded:
        return forwarded[:64]
    return request.client.host[:64] if request.client else "unknown"


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "daily_quota": int(row["daily_quota"]),
        "quota_used_today": int(row.get("quota_used_today") or 0),
        "created_at": row["created_at"],
    }


def _needs_refresh(expires_at: str | None) -> bool:
    if not expires_at:
        return False
    try:
        from datetime import datetime

        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        return exp <= (utc_now() + timedelta(seconds=REFRESH_SKEW_SECONDS))
    except ValueError:
        return True


def _extract_token(request: Request) -> tuple[str | None, bool]:
    """Return (raw_token, used_cookie). Bearer takes precedence for desktop clients."""
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok:
            return tok, False
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_tok:
        return cookie_tok, True
    return None, False


def _enforce_cookie_csrf(request: Request, used_cookie: bool) -> None:
    if (
        used_cookie
        and request.method in {"POST", "PATCH", "PUT", "DELETE"}
        and request.headers.get("X-Davin-Client") != "1"
    ):
        raise HTTPException(status_code=403, detail="Missing CSRF header X-Davin-Client.")


def create_auth_app(
    settings: AuthServerSettings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    cfg = settings or AuthServerSettings()
    key_val = cfg.master_encryption_key.get_secret_value().strip()
    if not key_val:
        if cfg.allow_ephemeral_dev_key:
            key_val = TokenCipher.generate_key()
            log.warning(
                "Using ephemeral MASTER_ENCRYPTION_KEY for dev only. "
                "Set MASTER_ENCRYPTION_KEY in .env.server before production!"
            )
        else:
            raise RuntimeError(
                "MASTER_ENCRYPTION_KEY must be set when allow_ephemeral_dev_key=False."
            )

    cipher = TokenCipher(key_val)
    db = AuthDatabase(cfg.db_path)
    limiter = SlidingWindowRateLimiter()
    owns_client = http_client is None
    shared_client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(30.0))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        try:
            yield
        finally:
            if owns_client:
                await shared_client.aclose()

    app = FastAPI(
        title="DAVIN Auth Relay",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.cipher = cipher

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        log.exception("Unhandled error on %s", request.url.path)
        db.log_activity(
            user_id=None,
            client_ip=_client_ip(request),
            category="security",
            event_name="server.unhandled_error",
            meta={"path": request.url.path[:100]},
        )
        return JSONResponse({"detail": "Internal server error."}, status_code=500)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none';",
        )
        return response

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def require_user(request: Request) -> dict[str, Any]:
        raw_tok, used_cookie = _extract_token(request)
        if not raw_tok:
            raise HTTPException(status_code=401, detail="Authentication required.")
        try:
            _enforce_cookie_csrf(request, used_cookie)
        except HTTPException:
            db.log_activity(
                user_id=None,
                client_ip=_client_ip(request),
                category="security",
                event_name="security.csrf_blocked",
                meta={"path": request.url.path[:80]},
            )
            raise
        user = db.get_session_user(sha256_hex(raw_tok))
        if not user:
            raise HTTPException(status_code=401, detail="Session expired or revoked.")
        return user

    def require_admin(request: Request) -> dict[str, Any]:
        user = require_user(request)
        if user["role"] != "admin":
            db.log_activity(
                user_id=str(user["id"]),
                client_ip=_client_ip(request),
                category="security",
                event_name="security.admin_denied",
                meta={"path": request.url.path[:80]},
            )
            raise HTTPException(status_code=403, detail="Admin role required.")
        return user

    def issue_session(response: Response, user: dict[str, Any], client_type: str) -> dict[str, Any]:
        ctype = "desktop" if client_type == "desktop" else "web"
        raw_tok = new_opaque_token(32)
        exp = db.create_session(
            token_hash=sha256_hex(raw_tok),
            user_id=user["id"],
            client_type=ctype,
            ttl_hours=cfg.session_ttl_hours,
        )
        if ctype == "web":
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=raw_tok,
                httponly=True,
                secure=cfg.cookie_secure,
                samesite="lax",
                max_age=cfg.session_ttl_hours * 3600,
                path="/",
            )
            return {"user": _public_user(user), "expires_at": exp}
        return {"user": _public_user(user), "access_token": raw_tok, "expires_at": exp}

    async def ensure_fresh_access_token(acc_row: dict[str, Any]) -> str:
        access_tok = cipher.decrypt(str(acc_row["access_token_enc"]))
        platform = str(acc_row["platform"])
        if not _needs_refresh(acc_row.get("access_expires_at")):
            return access_tok
        refresh_enc = acc_row.get("refresh_token_enc")
        if not refresh_enc:
            return access_tok
        refresh_tok = cipher.decrypt(str(refresh_enc))
        if platform == "youtube":
            refreshed = await refresh_youtube_token(shared_client, cfg, refresh_tok)
        elif platform == "tiktok":
            refreshed = await refresh_tiktok_token(shared_client, cfg, refresh_tok)
        else:
            return access_tok
        new_acc_enc = cipher.encrypt(refreshed["access_token"])
        new_ref_enc = (
            cipher.encrypt(refreshed["refresh_token"]) if refreshed.get("refresh_token") else None
        )
        # Save rotated refresh token atomically before returning!
        db.update_connected_tokens(
            str(acc_row["id"]),
            access_token_enc=new_acc_enc,
            refresh_token_enc=new_ref_enc,
            access_expires_at=refreshed.get("access_expires_at"),
        )
        return str(refreshed["access_token"])

    # --- Public / UI ---

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "platforms": {
                "youtube": bool(
                    cfg.youtube_client_id and cfg.youtube_client_secret.get_secret_value()
                ),
                "facebook": bool(cfg.meta_app_id and cfg.meta_app_secret.get_secret_value()),
                "tiktok": bool(
                    cfg.tiktok_client_key and cfg.tiktok_client_secret.get_secret_value()
                ),
                "google_signin": bool(
                    cfg.google_login_client_id
                    and cfg.google_login_client_secret.get_secret_value()
                ),
            },
            "public_signup": cfg.allow_public_signup,
        }

    # --- User Auth ---

    @app.post("/api/auth/register")
    async def register(
        body: RegisterRequest, request: Request, response: Response
    ) -> dict[str, Any]:
        ip = _client_ip(request)
        if not limiter.allow(f"reg:{ip}", limit=5, window_seconds=60.0):
            db.log_activity(
                user_id=None,
                client_ip=ip,
                category="security",
                event_name="security.rate_limited",
                meta={"endpoint": "register"},
            )
            raise HTTPException(status_code=429, detail="Too many requests. Try again shortly.")
        if not cfg.allow_public_signup and db.count_users() > 0:
            raise HTTPException(status_code=403, detail="Public signup is disabled.")
        if "@" not in body.email or "." not in body.email.split("@")[-1]:
            raise HTTPException(status_code=400, detail="Enter a valid email address.")
        clean_email = body.email.strip().lower()
        if db.get_user_by_email(clean_email):
            raise HTTPException(status_code=409, detail="Email is already registered.")
        bootstrap = cfg.admin_bootstrap_email.strip().lower()
        is_first = db.count_users() == 0
        role = "admin" if (is_first and (not bootstrap or clean_email == bootstrap)) else "user"
        if bootstrap and clean_email == bootstrap:
            role = "admin"
        try:
            pw_hash = hash_password(body.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        user = db.create_user(
            email=clean_email,
            display_name=body.display_name,
            password_hash=pw_hash,
            role=role,
            daily_quota=cfg.default_daily_quota,
        )
        db.log_audit(
            actor_user_id=user["id"],
            action="user.register",
            target_type="user",
            target_id=user["id"],
            detail={"role": role, "client_type": body.client_type},
        )
        return issue_session(response, user, body.client_type)

    @app.post("/api/auth/login")
    async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        if not limiter.allow(f"login:{ip}", limit=10, window_seconds=60.0):
            db.log_activity(
                user_id=None,
                client_ip=ip,
                category="security",
                event_name="security.rate_limited",
                meta={"endpoint": "login"},
            )
            raise HTTPException(status_code=429, detail="Too many login attempts. Wait a minute.")
        user = db.get_user_by_email(body.email)
        if not user or not verify_password(body.password, str(user["password_hash"])):
            db.log_activity(
                user_id=str(user["id"]) if user else None,
                client_ip=ip,
                category="security",
                event_name="security.login_failed",
                meta={"client_type": body.client_type},
            )
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        if not user["is_active"]:
            db.log_activity(
                user_id=str(user["id"]),
                client_ip=ip,
                category="security",
                event_name="security.disabled_login",
            )
            raise HTTPException(status_code=403, detail="Account is disabled by admin.")
        db.log_activity(
            user_id=str(user["id"]),
            client_ip=ip,
            category="ui_click",
            event_name="auth.login_ok",
            meta={"client_type": body.client_type},
        )
        return issue_session(response, user, body.client_type)

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, bool]:
        raw_tok, used_cookie = _extract_token(request)
        if raw_tok:
            _enforce_cookie_csrf(request, used_cookie)
            db.delete_session(sha256_hex(raw_tok))
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/auth/google/status")
    async def google_signin_status() -> dict[str, bool]:
        configured = bool(
            cfg.google_login_client_id and cfg.google_login_client_secret.get_secret_value()
        )
        # Do not expose internal server configuration variable names to end users.
        return {"enabled": configured}

    @app.get("/api/me")
    async def me(request: Request) -> dict[str, Any]:
        user = require_user(request)
        return {
            "user": _public_user(user),
            "accounts": db.list_connected_accounts(user["id"]),
            "facebook_pages": db.list_facebook_pages(user["id"]),
        }

    @app.post("/api/me/delete")
    async def delete_my_account(request: Request, response: Response) -> dict[str, bool]:
        user = require_user(request)
        db.log_audit(
            actor_user_id=user["id"],
            action="user.self_delete",
            target_type="user",
            target_id=user["id"],
        )
        db.delete_user(user["id"])
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return {"deleted": True}

    # --- OAuth Connect & Callback (Server-side secrets, HTTPS redirect URI) ---

    @app.post("/api/auth/oauth/{platform}/start")
    async def oauth_start(
        platform: str, body: OAuthStartRequest, request: Request
    ) -> dict[str, str]:
        if platform not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=404, detail="Unknown platform.")
        user = require_user(request)
        mode = "desktop" if body.mode == "desktop" else "web"
        state = new_opaque_token(24)
        verifier = pkce_verifier()
        redirect_uri = cfg.redirect_uri_for(platform)
        if (
            cfg.require_https_redirects_in_prod
            and not cfg.allow_ephemeral_dev_key
            and not redirect_uri.startswith("https://")
        ):
            raise HTTPException(
                status_code=500, detail="SERVER_PUBLIC_URL must use https:// in production."
            )
        try:
            authorize_url = build_authorize_url(
                cfg,
                platform=platform,
                state=state,
                verifier=verifier,
                redirect_uri=redirect_uri,
                rerequest=body.rerequest,
            )
        except ProviderError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        db.save_oauth_state(
            state=state,
            user_id=user["id"],
            platform=platform,
            mode=mode,
            pkce_verifier=verifier,
            redirect_uri=redirect_uri,
            ttl_minutes=cfg.oauth_state_ttl_minutes,
        )
        return {"authorize_url": authorize_url, "state": state, "redirect_uri": redirect_uri}

    @app.get("/oauth/{platform}/callback")
    async def oauth_callback(
        platform: str,
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> Response:
        if platform not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=404, detail="Unknown platform.")
        if error:
            safe_err = html.escape(error)
            return HTMLResponse(
                f"<h1>Authorization cancelled</h1><p>{safe_err}</p>", status_code=400
            )
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing code or state.")
        row = db.consume_oauth_state(state, platform)
        if not row:
            db.log_activity(
                user_id=None,
                client_ip="oauth-callback",
                category="security",
                event_name="security.oauth_state_invalid",
                meta={"platform": platform},
            )
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state.")
        user = db.get_user_by_id(str(row["user_id"]))
        if not user or not user["is_active"]:
            raise HTTPException(status_code=403, detail="User account unavailable.")

        try:
            if platform == "youtube":
                info = await exchange_youtube_code(
                    shared_client,
                    cfg,
                    code=code,
                    redirect_uri=str(row["redirect_uri"]),
                    verifier=str(row["pkce_verifier"]),
                )
            elif platform == "facebook":
                info = await exchange_facebook_code(
                    shared_client,
                    cfg,
                    code=code,
                    redirect_uri=str(row["redirect_uri"]),
                )
            else:
                info = await exchange_tiktok_code(
                    shared_client,
                    cfg,
                    code=code,
                    redirect_uri=str(row["redirect_uri"]),
                    verifier=str(row["pkce_verifier"]),
                )
        except ProviderError as exc:
            safe_msg = html.escape(str(exc))
            return HTMLResponse(
                f"<h1>Connection failed</h1><p>{safe_msg}</p>", status_code=502
            )

        acc = db.upsert_connected_account(
            user_id=str(user["id"]),
            platform=platform,
            external_id=str(info["external_id"]),
            display_name=str(info["display_name"]),
            avatar_url=info.get("avatar_url"),
            scopes=str(info.get("scopes") or ""),
            access_token_enc=cipher.encrypt(str(info["access_token"])),
            refresh_token_enc=(
                cipher.encrypt(str(info["refresh_token"])) if info.get("refresh_token") else None
            ),
            access_expires_at=info.get("access_expires_at"),
        )
        pages_count = 0
        if platform == "facebook":
            enc_pages = [
                {
                    "page_id": p["page_id"],
                    "name": p["name"],
                    "category": p.get("category", ""),
                    "tasks": p.get("tasks", []),
                    "page_token_enc": cipher.encrypt(str(p["access_token"])),
                }
                for p in info.get("pages") or []
            ]
            synced = db.replace_facebook_pages(
                user_id=str(user["id"]),
                fb_account_id=str(acc["id"]),
                pages=enc_pages,
            )
            pages_count = len(synced)

        db.mark_onboarding_connected(str(user["email"]), platform)
        db.log_audit(
            actor_user_id=str(user["id"]),
            action=f"oauth.connected.{platform}",
            target_type="connected_account",
            target_id=str(acc["id"]),
            detail={"external_id": acc["external_id"], "fb_pages": pages_count},
        )
        if str(row["mode"]) == "web":
            return RedirectResponse(url=f"/?connected={platform}", status_code=302)
        safe_name = html.escape(str(info["display_name"]))
        extra = (
            f"<p>Auto-listed {pages_count} Facebook Page(s).</p>"
            if platform == "facebook"
            else ""
        )
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Connected</title></head><body>"
            f"<h1>{platform.title()} connected!</h1>"
            f"<p>Account: {safe_name}</p>{extra}"
            "<p>You can close this tab and return to DAVIN Autoposter Desktop.</p>"
            "</body></html>"
        )

    # --- Accounts & Auto-Listed Facebook Pages ---

    @app.get("/api/accounts")
    async def list_my_accounts(request: Request) -> dict[str, Any]:
        user = require_user(request)
        return {
            "accounts": db.list_connected_accounts(user["id"]),
            "facebook_pages": db.list_facebook_pages(user["id"]),
        }

    @app.delete("/api/accounts/{account_id}")
    async def disconnect_my_account(account_id: str, request: Request) -> dict[str, bool]:
        user = require_user(request)
        removed = db.disconnect_account(user["id"], account_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Account not found.")
        db.log_audit(
            actor_user_id=user["id"],
            action="account.disconnect",
            target_type="connected_account",
            target_id=account_id,
        )
        return {"deleted": True}

    @app.post("/api/facebook/pages/refresh")
    async def refresh_my_facebook_pages(request: Request) -> dict[str, Any]:
        user = require_user(request)
        fb_accounts = db.list_connected_accounts(user["id"], platform="facebook")
        if not fb_accounts:
            raise HTTPException(status_code=404, detail="No connected Facebook account.")
        total_synced: list[dict[str, Any]] = []
        for summary in fb_accounts:
            secret = db.get_connected_account_secret(
                user["id"], "facebook", str(summary["external_id"])
            )
            if not secret:
                continue
            user_tok = cipher.decrypt(str(secret["access_token_enc"]))
            try:
                raw_pages = await fetch_all_facebook_pages(shared_client, cfg, user_tok)
            except ProviderError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            enc_pages = [
                {
                    "page_id": p["page_id"],
                    "name": p["name"],
                    "category": p.get("category", ""),
                    "tasks": p.get("tasks", []),
                    "page_token_enc": cipher.encrypt(str(p["access_token"])),
                }
                for p in raw_pages
            ]
            total_synced = db.replace_facebook_pages(
                user_id=user["id"],
                fb_account_id=str(secret["id"]),
                pages=enc_pages,
            )
        return {"pages": total_synced, "count": len(total_synced)}

    # --- Token Broker (scoped short-lived token release for Direct Desktop Uploads) ---

    @app.post("/api/broker/token/{platform}/{external_id}")
    async def broker_release_token(
        platform: str, external_id: str, request: Request
    ) -> dict[str, Any]:
        if platform not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=404, detail="Unsupported platform.")
        user = require_user(request)
        if not limiter.allow(f"broker:{user['id']}", limit=60, window_seconds=60.0):
            db.log_activity(
                user_id=str(user["id"]),
                client_ip=_client_ip(request),
                category="security",
                event_name="security.rate_limited",
                meta={"endpoint": "broker_token"},
            )
            raise HTTPException(status_code=429, detail="Rate limit exceeded.")
        allowed, used, limit = db.consume_daily_quota(user["id"])
        if not allowed:
            db.log_activity(
                user_id=str(user["id"]),
                client_ip=_client_ip(request),
                category="security",
                event_name="security.quota_exceeded",
                meta={"platform": platform, "used": used, "limit": limit},
            )
            raise HTTPException(
                status_code=429,
                detail=f"Daily upload quota reached ({used}/{limit}). Contact admin.",
            )
        if platform == "facebook":
            page = db.get_facebook_page_secret(user["id"], external_id)
            if not page:
                raise HTTPException(status_code=404, detail="Facebook Page not found for user.")
            tok = cipher.decrypt(str(page["page_token_enc"]))
            db.log_audit(
                actor_user_id=user["id"],
                action="broker.token.facebook_page",
                target_type="facebook_page",
                target_id=external_id,
            )
            return {
                "platform": "facebook",
                "external_id": external_id,
                "display_name": str(page["name"]),
                "access_token": tok,
                "expires_at": None,
                "quota_used_today": used,
                "daily_quota": limit,
            }

        acc = db.get_connected_account_secret(user["id"], platform, external_id)
        if not acc:
            raise HTTPException(status_code=404, detail=f"{platform} account not found for user.")
        try:
            fresh_tok = await ensure_fresh_access_token(acc)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        db.log_audit(
            actor_user_id=user["id"],
            action=f"broker.token.{platform}",
            target_type="connected_account",
            target_id=str(acc["id"]),
        )
        refreshed_row = db.get_connected_account_secret(user["id"], platform, external_id)
        return {
            "platform": platform,
            "external_id": external_id,
            "display_name": str(acc["display_name"]),
            "access_token": fresh_tok,
            "expires_at": refreshed_row["access_expires_at"] if refreshed_row else None,
            "quota_used_today": used,
            "daily_quota": limit,
        }

    @app.get("/api/broker/tiktok/{open_id}/creator-info")
    async def broker_tiktok_creator_info(open_id: str, request: Request) -> dict[str, Any]:
        user = require_user(request)
        acc = db.get_connected_account_secret(user["id"], "tiktok", open_id)
        if not acc:
            raise HTTPException(status_code=404, detail="TikTok account not found for user.")
        try:
            fresh_tok = await ensure_fresh_access_token(acc)
            info = await query_tiktok_creator_info(shared_client, cfg, fresh_tok)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"open_id": open_id, "creator_info": info}

    # --- Meta Data Deletion Callback (HMAC-SHA256 signed_request) ---

    @app.post("/api/meta/data-deletion")
    async def meta_data_deletion(signed_request: str = Form(...)) -> JSONResponse:
        payload = verify_meta_signed_request(
            signed_request, cfg.meta_app_secret.get_secret_value()
        )
        if not payload or not payload.get("user_id"):
            raise HTTPException(status_code=400, detail="Invalid signed_request.")
        ext_uid = str(payload["user_id"])
        code = new_opaque_token(12)
        db.delete_facebook_data_by_external_user(ext_uid, code)
        status_url = f"{cfg.server_public_url.rstrip('/')}/data-deletion-status/{code}"
        return JSONResponse({"url": status_url, "confirmation_code": code})

    @app.get("/data-deletion-status/{confirmation_code}")
    async def meta_data_deletion_status(confirmation_code: str) -> HTMLResponse:
        rec = db.get_deletion_request(confirmation_code)
        if not rec:
            raise HTTPException(status_code=404, detail="Confirmation code not found.")
        safe_code = html.escape(str(rec["confirmation_code"]))
        safe_status = html.escape(str(rec["status"]))
        safe_at = html.escape(str(rec["created_at"]))
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Data Deletion Status</title></head><body>"
            "<h1>Facebook Data Deletion Status</h1>"
            f"<p>Confirmation code: <strong>{safe_code}</strong></p>"
            f"<p>Status: <strong>{safe_status}</strong> ({safe_at})</p>"
            "</body></html>"
        )

    @app.post("/api/telemetry/events")
    async def ingest_telemetry(body: TelemetryEventRequest, request: Request) -> dict[str, bool]:
        """Receive sanitized in-app click/job/file-integrity telemetry for developer review."""
        user = require_user(request)
        if body.category not in TELEMETRY_CATEGORIES:
            raise HTTPException(status_code=400, detail="Invalid telemetry category.")
        if not limiter.allow(f"tel:{user['id']}", limit=120, window_seconds=60.0):
            raise HTTPException(status_code=429, detail="Telemetry rate limit exceeded.")
        db.log_activity(
            user_id=str(user["id"]),
            client_ip=_client_ip(request),
            category=body.category,
            event_name=body.event_name,
            meta=sanitize_telemetry_meta(body.meta),
        )
        return {"recorded": True}

    # --- Admin Panel API ---

    @app.get("/api/admin/overview")
    async def admin_overview(request: Request) -> dict[str, Any]:
        require_admin(request)
        users = db.list_users()
        return {
            "stats": {
                "total_users": len(users),
                "active_users": sum(1 for u in users if u["is_active"]),
                "total_fb_pages": sum(int(u["fb_page_count"]) for u in users),
                "total_connected_accounts": sum(int(u["connected_count"]) for u in users),
            },
            "portal_links": {
                "google_console": cfg.google_console_url,
                "meta_roles": cfg.meta_roles_url,
                "tiktok_sandbox": cfg.tiktok_sandbox_url,
            },
            "redirect_uris": {
                p: cfg.redirect_uri_for(p) for p in sorted(SUPPORTED_PLATFORMS)
            },
        }

    @app.get("/api/admin/users")
    async def admin_list_users(request: Request) -> dict[str, Any]:
        require_admin(request)
        return {"users": db.list_users()}

    @app.patch("/api/admin/users/{user_id}")
    async def admin_update_user(
        user_id: str, body: AdminUpdateUserRequest, request: Request
    ) -> dict[str, Any]:
        admin = require_admin(request)
        if body.role is not None and body.role not in {"user", "admin"}:
            raise HTTPException(status_code=400, detail="Role must be 'user' or 'admin'.")
        if user_id == admin["id"] and body.is_active is False:
            raise HTTPException(status_code=400, detail="Admin cannot disable their own account.")
        updated = db.update_user_admin(
            user_id,
            is_active=body.is_active,
            daily_quota=body.daily_quota,
            role=body.role,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="User not found.")
        db.log_audit(
            actor_user_id=admin["id"],
            action="admin.user.update",
            target_type="user",
            target_id=user_id,
            detail=body.model_dump(exclude_none=True),
        )
        return {"user": _public_user(updated)}

    @app.get("/api/admin/onboarding")
    async def admin_list_onboarding(request: Request) -> dict[str, Any]:
        require_admin(request)
        return {"items": db.list_onboarding()}

    @app.post("/api/admin/onboarding")
    async def admin_add_onboarding(
        body: OnboardingCreateRequest, request: Request
    ) -> dict[str, Any]:
        admin = require_admin(request)
        if body.platform not in SUPPORTED_PLATFORMS:
            raise HTTPException(status_code=400, detail="Unsupported platform.")
        if body.status not in {"pending", "added_in_portal", "connected", "rejected"}:
            raise HTTPException(status_code=400, detail="Invalid status.")
        entry = db.add_onboarding_entry(
            email=body.email,
            platform=body.platform,
            platform_handle=body.platform_handle,
            status=body.status,
            note=body.note,
            updated_by=str(admin["email"]),
        )
        db.log_audit(
            actor_user_id=admin["id"],
            action="admin.onboarding.add",
            target_type="onboarding",
            target_id=str(entry["id"]),
            detail={"email": body.email, "platform": body.platform},
        )
        return {"item": entry}

    @app.patch("/api/admin/onboarding/{entry_id}")
    async def admin_update_onboarding(
        entry_id: str, body: OnboardingUpdateRequest, request: Request
    ) -> dict[str, Any]:
        admin = require_admin(request)
        if body.status is not None and body.status not in {
            "pending", "added_in_portal", "connected", "rejected"
        }:
            raise HTTPException(status_code=400, detail="Invalid status.")
        updated = db.update_onboarding_entry(
            entry_id, status=body.status, note=body.note, updated_by=str(admin["email"])
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Entry not found.")
        return {"item": updated}

    @app.get("/api/admin/meta-roles")
    async def admin_sync_meta_roles(request: Request) -> dict[str, Any]:
        """Read-only Meta role lookup (Meta forbids adding/removing testers via API)."""
        require_admin(request)
        try:
            roles = await fetch_meta_app_roles_readonly(shared_client, cfg)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {
            "read_only": True,
            "note": (
                "Meta Graph API only permits GET /{app-id}/roles; "
                "add testers in App Dashboard."
            ),
            "roles": roles,
        }

    @app.get("/api/admin/audit")
    async def admin_audit_log(
        request: Request, limit: int = Query(default=100, ge=1, le=500)
    ) -> dict[str, Any]:
        require_admin(request)
        return {"entries": db.list_audit(limit=limit)}

    @app.get("/api/admin/activity")
    async def admin_activity_log(
        request: Request,
        category: str | None = Query(default=None),
        limit: int = Query(default=150, ge=1, le=500),
    ) -> dict[str, Any]:
        require_admin(request)
        if category is not None and category not in TELEMETRY_CATEGORIES:
            raise HTTPException(status_code=400, detail="Invalid category filter.")
        return {
            "alerts": db.count_activity_alerts(),
            "entries": db.list_activity(category=category, limit=limit),
        }

    return app


def main() -> None:
    import uvicorn

    cfg = AuthServerSettings()
    uvicorn.run(
        create_auth_app(cfg),
        host=cfg.server_host,
        port=cfg.server_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
