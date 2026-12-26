"""Tests for the Hybrid HTTPS Auth Relay & Admin Server."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from pydantic import SecretStr

from cloud_app.auth_server.app import create_auth_app
from cloud_app.auth_server.config import AuthServerSettings
from cloud_app.auth_server.security import TokenCipher


def _make_settings(tmp_path: Path) -> AuthServerSettings:
    return AuthServerSettings(
        _env_file=None,
        server_public_url="https://auth.example.test",
        db_path=tmp_path / "auth.db",
        master_encryption_key=SecretStr(TokenCipher.generate_key()),
        allow_ephemeral_dev_key=False,
        allow_public_signup=True,
        admin_bootstrap_email="admin@example.test",
        default_daily_quota=2,
        youtube_client_id="yt-cid",
        youtube_client_secret=SecretStr("yt-secret-NEVER-LEAK"),
        meta_app_id="123456",
        meta_app_secret=SecretStr("meta-secret-NEVER-LEAK"),
        meta_graph_version="v27.0",
        tiktok_client_key="tt-key",
        tiktok_client_secret=SecretStr("tt-secret-NEVER-LEAK"),
        google_auth_url="https://accounts.google.com/o/oauth2/v2/auth",
        google_token_url="https://oauth2.googleapis.com/token",
        youtube_api_base="https://www.googleapis.com/youtube/v3",
        meta_dialog_base="https://www.facebook.com",
        meta_graph_base="https://graph.facebook.com",
        tiktok_auth_url="https://www.tiktok.com/v2/auth/authorize/",
        tiktok_api_base="https://open.tiktokapis.com",
    )


def _sign_meta_request(payload: dict[str, str], secret: str) -> str:
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).rstrip(b"=")
    sig = hmac.new(secret.encode("utf-8"), payload_b64, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=")
    return f"{sig_b64.decode('ascii')}.{payload_b64.decode('ascii')}"


@pytest.mark.asyncio
async def test_auth_rbac_csrf_and_onboarding(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    app = create_auth_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://auth.example.test") as c:
        # Health & optional Google Sign-In status
        h = await c.get("/api/health")
        assert h.status_code == 200
        assert h.json()["platforms"]["facebook"] is True
        gs = await c.get("/api/auth/google/status")
        assert gs.json()["enabled"] is False

        # First user matching bootstrap email becomes admin (web cookie)
        r1 = await c.post(
            "/api/auth/register",
            json={
                "email": "admin@example.test",
                "password": "StrongPassword1!",
                "display_name": "Admin User",
                "client_type": "web",
            },
            headers={"X-Davin-Client": "1"},
        )
        assert r1.status_code == 200
        assert r1.json()["user"]["role"] == "admin"

        # Cookie mutation without CSRF header is blocked
        bad_csrf = await c.post("/api/auth/logout")
        assert bad_csrf.status_code == 403

        # Admin panel works with CSRF header
        ov = await c.get("/api/admin/overview", headers={"X-Davin-Client": "1"})
        assert ov.status_code == 200
        assert ov.json()["redirect_uris"]["facebook"] == (
            "https://auth.example.test/oauth/facebook/callback"
        )

        # Onboarding entry
        ob = await c.post(
            "/api/admin/onboarding",
            json={"email": "user@example.test", "platform": "facebook", "platform_handle": "fb1"},
            headers={"X-Davin-Client": "1"},
        )
        assert ob.status_code == 200
        assert ob.json()["item"]["status"] == "pending"

        # Second user (desktop Bearer) is strictly 'user' role and blocked from admin API
        r2 = await c.post(
            "/api/auth/register",
            json={
                "email": "user@example.test",
                "password": "UserPassword2!",
                "display_name": "Creator",
                "client_type": "desktop",
            },
        )
        assert r2.status_code == 200
        user_tok = r2.json()["access_token"]
        user_id = r2.json()["user"]["id"]
        assert r2.json()["user"]["role"] == "user"

        deny = await c.get(
            "/api/admin/users", headers={"Authorization": f"Bearer {user_tok}"}
        )
        assert deny.status_code == 403

        # Admin disables user -> user's Bearer session immediately revoked
        dis = await c.patch(
            f"/api/admin/users/{user_id}",
            json={"is_active": False},
            headers={"X-Davin-Client": "1"},
        )
        assert dis.status_code == 200
        revoked = await c.get("/api/me", headers={"Authorization": f"Bearer {user_tok}"})
        assert revoked.status_code == 401


@pytest.mark.asyncio
@respx.mock
async def test_facebook_paginated_autolist_broker_isolation_and_data_deletion(
    tmp_path: Path,
) -> None:
    cfg = _make_settings(tmp_path)
    upstream = httpx.AsyncClient()
    app = create_auth_app(cfg, http_client=upstream)

    respx.get("https://graph.facebook.com/v27.0/oauth/access_token").mock(
        side_effect=[
            httpx.Response(200, json={"access_token": "short-fb-tok"}),
            httpx.Response(200, json={"access_token": "long-fb-tok", "expires_in": 5184000}),
        ]
    )
    respx.get("https://graph.facebook.com/v27.0/me").mock(
        return_value=httpx.Response(200, json={"id": "fb-user-42", "name": "Davin Creator"})
    )
    respx.get("https://graph.facebook.com/v27.0/me/accounts").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "101",
                            "name": "Page One",
                            "category": "Creator",
                            "tasks": ["CREATE_CONTENT"],
                            "access_token": "page-tok-101",
                        }
                    ],
                    "paging": {
                        "next": "https://graph.facebook.com/v27.0/me/accounts?after=CURSOR2"
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "202",
                            "name": "ទំព័រខ្មែរទី២",
                            "category": "Entertainment",
                            "tasks": ["CREATE_CONTENT"],
                            "access_token": "page-tok-202",
                        }
                    ],
                    "paging": {"next": "https://evil.example.com/steal"},
                },
            ),
        ]
    )
    respx.get("https://graph.facebook.com/v27.0/123456/roles").mock(
        return_value=httpx.Response(
            200, json={"data": [{"user": "fb-user-42", "role": "testers"}]}
        )
    )

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="https://auth.example.test"
        ) as c:
            a_reg = await c.post(
                "/api/auth/register",
                json={
                    "email": "admin@example.test",
                    "password": "Password123!",
                    "display_name": "Creator A",
                    "client_type": "desktop",
                },
            )
            tok_a = a_reg.json()["access_token"]
            hdr_a = {"Authorization": f"Bearer {tok_a}"}

            b_reg = await c.post(
                "/api/auth/register",
                json={
                    "email": "other@example.test",
                    "password": "Password456!",
                    "display_name": "Creator B",
                    "client_type": "desktop",
                },
            )
            tok_b = b_reg.json()["access_token"]
            hdr_b = {"Authorization": f"Bearer {tok_b}"}

            start = await c.post(
                "/api/auth/oauth/facebook/start", json={"mode": "desktop"}, headers=hdr_a
            )
            assert start.status_code == 200
            qs = parse_qs(urlparse(start.json()["authorize_url"]).query)
            assert qs["redirect_uri"] == ["https://auth.example.test/oauth/facebook/callback"]
            state = qs["state"][0]

            cb = await c.get(f"/oauth/facebook/callback?code=CODE1&state={state}")
            assert cb.status_code == 200
            assert "Auto-listed 2 Facebook Page(s)." in cb.text

            # User A sees BOTH paginated Pages (SSRF evil next URL was ignored!)
            me_a = await c.get("/api/me", headers=hdr_a)
            pages = me_a.json()["facebook_pages"]
            assert [p["page_id"] for p in pages] == ["101", "202"]

            # User B cannot see or request User A's Page token
            deny = await c.post("/api/broker/token/facebook/101", headers=hdr_b)
            assert deny.status_code == 404

            # User A gets Page token (no client secret leaked!), daily quota=2 enforced
            t1 = await c.post("/api/broker/token/facebook/101", headers=hdr_a)
            assert t1.status_code == 200
            assert t1.json()["access_token"] == "page-tok-101"
            assert "meta-secret" not in t1.text
            assert "refresh_token" not in t1.json()

            t2 = await c.post("/api/broker/token/facebook/202", headers=hdr_a)
            assert t2.status_code == 200
            t3 = await c.post("/api/broker/token/facebook/101", headers=hdr_a)
            assert t3.status_code == 429

            # Read-only Meta roles sync
            roles = await c.get("/api/admin/meta-roles", headers=hdr_a)
            assert roles.status_code == 200
            assert roles.json()["read_only"] is True
            assert roles.json()["roles"][0]["user"] == "fb-user-42"

            # Meta Data Deletion Callback (invalid sig rejected, valid sig deletes FB data)
            bad_del = await c.post(
                "/api/meta/data-deletion", data={"signed_request": "bad.payload"}
            )
            assert bad_del.status_code == 400
            signed = _sign_meta_request({"user_id": "fb-user-42"}, "meta-secret-NEVER-LEAK")
            good_del = await c.post(
                "/api/meta/data-deletion", data={"signed_request": signed}
            )
            assert good_del.status_code == 200
            code = good_del.json()["confirmation_code"]
            st_page = await c.get(f"/data-deletion-status/{code}")
            assert st_page.status_code == 200
            assert "completed" in st_page.text

            me_after = await c.get("/api/me", headers=hdr_a)
            assert me_after.json()["facebook_pages"] == []
    finally:
        await upstream.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_tiktok_hex_pkce_creator_info_and_rotated_refresh(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    upstream = httpx.AsyncClient()
    app = create_auth_app(cfg, http_client=upstream)

    respx.post("https://open.tiktokapis.com/v2/oauth/token/").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "access_token": "tt-acc-1",
                    "refresh_token": "tt-ref-1",
                    "open_id": "open-999",
                    "expires_in": 10,  # Forces immediate refresh on broker call
                    "scope": "user.info.basic,video.upload,video.publish",
                },
            ),
            httpx.Response(
                200,
                json={
                    "access_token": "tt-acc-2",
                    "refresh_token": "tt-ref-2",
                    "expires_in": 86400,
                },
            ),
        ]
    )
    respx.get("https://open.tiktokapis.com/v2/user/info/").mock(
        return_value=httpx.Response(
            200, json={"data": {"user": {"display_name": "Khmer TT", "avatar_url": ""}}}
        )
    )
    respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "creator_nickname": "Khmer TT",
                    "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
                    "comment_disabled": False,
                    "duet_disabled": True,
                    "stitch_disabled": False,
                    "max_video_post_duration_sec": 60,
                },
                "error": {"code": "ok"},
            },
        )
    )

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="https://auth.example.test"
        ) as c:
            reg = await c.post(
                "/api/auth/register",
                json={
                    "email": "tt@example.test",
                    "password": "Password123!",
                    "display_name": "TT User",
                    "client_type": "desktop",
                },
            )
            hdr = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            start = await c.post(
                "/api/auth/oauth/tiktok/start", json={"mode": "desktop"}, headers=hdr
            )
            qs = parse_qs(urlparse(start.json()["authorize_url"]).query)
            # Verify TikTok PKCE challenge is 64-char lowercase hex SHA-256
            chal = qs["code_challenge"][0]
            assert len(chal) == 64
            assert chal == chal.lower()

            cb = await c.get(f"/oauth/tiktok/callback?code=TTCODE&state={qs['state'][0]}")
            assert cb.status_code == 200

            ci = await c.get("/api/broker/tiktok/open-999/creator-info", headers=hdr)
            assert ci.status_code == 200
            assert ci.json()["creator_info"]["duet_disabled"] is True

            tok = await c.post("/api/broker/token/tiktok/open-999", headers=hdr)
            assert tok.status_code == 200
            assert tok.json()["access_token"] == "tt-acc-2"
            assert "tt-secret" not in tok.text
    finally:
        await upstream.aclose()


def test_auth_server_static_ui_security() -> None:
    static_dir = Path("cloud_app/auth_server/static")
    html_text = (static_dir / "index.html").read_text(encoding="utf-8")
    js_text = (static_dir / "app.js").read_text(encoding="utf-8")
    css_text = (static_dir / "style.css").read_text(encoding="utf-8")
    assert "http://" not in html_text and "https://" not in html_text
    assert "GOOGLE_LOGIN_CLIENT_ID" not in js_text
    for forbidden in (".innerHTML", ".outerHTML", "document.write"):
        assert forbidden not in js_text
    assert "Noto Sans Khmer" in css_text
    assert "letter-spacing: 0" in css_text


@pytest.mark.asyncio
async def test_hardening_hidden_docs_ratelimit_and_activity_telemetry(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    app = create_auth_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://auth.example.test") as c:
        # Internal API schema/docs completely hidden
        for hidden_path in ("/openapi.json", "/docs", "/redoc"):
            resp = await c.get(hidden_path)
            assert resp.status_code == 404

        # No internal env var names leaked in google status
        gs = await c.get("/api/auth/google/status")
        assert gs.json() == {"enabled": False}
        assert "GOOGLE_LOGIN_CLIENT_ID" not in gs.text

        # Register admin & normal user
        r_admin = await c.post(
            "/api/auth/register",
            json={
                "email": "admin@example.test",
                "password": "StrongPassword1!",
                "display_name": "Admin",
                "client_type": "desktop",
            },
        )
        hdr_admin = {"Authorization": f"Bearer {r_admin.json()['access_token']}"}
        r_user = await c.post(
            "/api/auth/register",
            json={
                "email": "norm@example.test",
                "password": "UserPassword2!",
                "display_name": "User",
                "client_type": "desktop",
            },
        )
        hdr_user = {"Authorization": f"Bearer {r_user.json()['access_token']}"}

        # Non-admin denied from activity monitor (and event logged!)
        deny = await c.get("/api/admin/activity", headers=hdr_user)
        assert deny.status_code == 403

        # Telemetry strips secret-like keys automatically
        tel = await c.post(
            "/api/telemetry/events",
            headers=hdr_user,
            json={
                "category": "ui_click",
                "event_name": "click.btn_test",
                "meta": {
                    "button": "btn_test",
                    "password": "MUST_NOT_BE_STORED",
                    "access_token": "SECRET_TOK",
                    "client_secret": "NOPE",
                },
            },
        )
        assert tel.status_code == 200

        # Brute-force login triggers 429 rate limit after 10 attempts
        statuses: list[int] = []
        for _ in range(11):
            lr = await c.post(
                "/api/auth/login",
                json={
                    "email": "admin@example.test",
                    "password": "WrongPassword!",
                    "client_type": "desktop",
                },
            )
            statuses.append(lr.status_code)
        assert 401 in statuses
        assert statuses[-1] == 429

        # Admin sees alerts, denied access, rate limits, and sanitized click metadata
        act = await c.get("/api/admin/activity?limit=50", headers=hdr_admin)
        assert act.status_code == 200
        data = act.json()
        assert data["alerts"]["security"] >= 11
        assert data["alerts"]["ui_click"] >= 1
        assert "MUST_NOT_BE_STORED" not in act.text
        assert "SECRET_TOK" not in act.text
        assert "NOPE" not in act.text
        names = {e["event_name"] for e in data["entries"]}
        assert "security.admin_denied" in names
        assert "security.rate_limited" in names
        assert "security.login_failed" in names
        assert "click.btn_test" in names


@pytest.mark.asyncio
@respx.mock
async def test_facebook_business_portfolio_owned_and_client_pages(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path).model_copy(update={"meta_include_business_scope": True})
    upstream = httpx.AsyncClient()
    app = create_auth_app(cfg, http_client=upstream)

    respx.get("https://graph.facebook.com/v27.0/oauth/access_token").mock(
        side_effect=[
            httpx.Response(200, json={"access_token": "short"}),
            httpx.Response(200, json={"access_token": "long", "expires_in": 3600}),
        ]
    )
    respx.get("https://graph.facebook.com/v27.0/me").mock(
        return_value=httpx.Response(200, json={"id": "u1", "name": "Biz Owner"})
    )
    respx.get("https://graph.facebook.com/v27.0/me/accounts").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": "p1", "name": "Personal Page", "access_token": "t1"}]},
        )
    )
    respx.get("https://graph.facebook.com/v27.0/me/businesses").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "b1", "name": "H-Bussines"}]})
    )
    respx.get("https://graph.facebook.com/v27.0/b1/owned_pages").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "p1", "name": "Personal Page", "access_token": "t1"},
                    {"id": "p24", "name": "Twenty4", "access_token": "t24"},
                ]
            },
        )
    )
    respx.get("https://graph.facebook.com/v27.0/b1/client_pages").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": "p99", "name": "Client Page", "access_token": "t99"}]},
        )
    )

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="https://auth.example.test"
        ) as c:
            reg = await c.post(
                "/api/auth/register",
                json={
                    "email": "admin@example.test",
                    "password": "Password123!",
                    "display_name": "Biz Owner",
                    "client_type": "desktop",
                },
            )
            hdr = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            start = await c.post(
                "/api/auth/oauth/facebook/start",
                json={"mode": "desktop", "rerequest": True},
                headers=hdr,
            )
            qs = parse_qs(urlparse(start.json()["authorize_url"]).query)
            assert "business_management" in qs["scope"][0]
            assert qs["auth_type"] == ["rerequest"]

            cb = await c.get(f"/oauth/facebook/callback?code=C&state={qs['state'][0]}")
            assert cb.status_code == 200
            assert "Auto-listed 3 Facebook Page(s)." in cb.text

            pages = (await c.get("/api/me", headers=hdr)).json()["facebook_pages"]
            assert sorted(p["page_id"] for p in pages) == ["p1", "p24", "p99"]
    finally:
        await upstream.aclose()
