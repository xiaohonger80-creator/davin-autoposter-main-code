"""Server-side OAuth exchange, token refresh, FB paginated auto-list, and TikTok creator info."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from cloud_app.auth_server.config import AuthServerSettings
from cloud_app.auth_server.db import fmt_utc, utc_now
from cloud_app.auth_server.security import (
    pkce_challenge_s256_b64url,
    pkce_challenge_tiktok_hex,
)

MAX_FB_PAGE_CURSOR_HOPS = 50


class ProviderError(RuntimeError):
    """Raised when an upstream OAuth or platform API request fails."""


def build_authorize_url(
    cfg: AuthServerSettings,
    *,
    platform: str,
    state: str,
    verifier: str,
    redirect_uri: str,
    rerequest: bool = False,
) -> str:
    if platform == "youtube":
        if not cfg.youtube_client_id or not cfg.youtube_client_secret.get_secret_value():
            raise ProviderError("YouTube OAuth is not configured on auth server.")
        params = {
            "client_id": cfg.youtube_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": cfg.youtube_oauth_scopes,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": pkce_challenge_s256_b64url(verifier),
            "code_challenge_method": "S256",
        }
        return f"{cfg.google_auth_url}?{urlencode(params)}"

    if platform == "facebook":
        if not cfg.meta_app_id or not cfg.meta_app_secret.get_secret_value():
            raise ProviderError("Facebook OAuth is not configured on auth server.")
        scopes = ["pages_show_list", "pages_read_engagement", "pages_manage_posts"]
        if cfg.meta_include_comments_scope:
            scopes.append("pages_manage_engagement")
        if cfg.meta_include_business_scope:
            scopes.append("business_management")
        params = {
            "client_id": cfg.meta_app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": ",".join(scopes),
            "state": state,
        }
        if rerequest:
            params["auth_type"] = "rerequest"
        base = cfg.meta_dialog_base.rstrip("/")
        return f"{base}/{cfg.meta_graph_version}/dialog/oauth?{urlencode(params)}"

    if platform == "tiktok":
        if not cfg.tiktok_client_key or not cfg.tiktok_client_secret.get_secret_value():
            raise ProviderError("TikTok OAuth is not configured on auth server.")
        scopes = ["user.info.basic", "video.upload"]
        if cfg.tiktok_enable_direct_post_scope:
            scopes.append("video.publish")
        params = {
            "client_key": cfg.tiktok_client_key,
            "response_type": "code",
            "scope": ",".join(scopes),
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": pkce_challenge_tiktok_hex(verifier),
            "code_challenge_method": "S256",
        }
        return f"{cfg.tiktok_auth_url}?{urlencode(params)}"

    raise ProviderError(f"Unsupported platform: {platform}")


def _expires_at_from_seconds(seconds: Any) -> str | None:
    if seconds is None:
        return None
    try:
        secs = int(seconds)
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    return fmt_utc(utc_now() + timedelta(seconds=secs))


async def exchange_youtube_code(
    client: httpx.AsyncClient,
    cfg: AuthServerSettings,
    *,
    code: str,
    redirect_uri: str,
    verifier: str,
) -> dict[str, Any]:
    resp = await client.post(
        cfg.google_token_url,
        data={
            "client_id": cfg.youtube_client_id,
            "client_secret": cfg.youtube_client_secret.get_secret_value(),
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
    )
    if resp.status_code >= 400:
        raise ProviderError(f"YouTube token exchange failed (HTTP {resp.status_code}).")
    data = resp.json()
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise ProviderError("YouTube token exchange returned no access_token.")

    ch_resp = await client.get(
        f"{cfg.youtube_api_base.rstrip('/')}/channels",
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if ch_resp.status_code >= 400:
        raise ProviderError(f"Failed to read YouTube channel profile (HTTP {ch_resp.status_code}).")
    items = ch_resp.json().get("items") or []
    if not items:
        raise ProviderError("No YouTube channel found on this Google account.")
    ch = items[0]
    snippet = ch.get("snippet") or {}
    thumbs = (snippet.get("thumbnails") or {}).get("default") or {}
    return {
        "external_id": str(ch["id"]),
        "display_name": str(snippet.get("title") or ch["id"]),
        "avatar_url": thumbs.get("url"),
        "scopes": str(data.get("scope") or cfg.youtube_oauth_scopes),
        "access_token": access_token,
        "refresh_token": str(data["refresh_token"]) if data.get("refresh_token") else None,
        "access_expires_at": _expires_at_from_seconds(data.get("expires_in")),
    }


async def refresh_youtube_token(
    client: httpx.AsyncClient, cfg: AuthServerSettings, refresh_token: str
) -> dict[str, Any]:
    resp = await client.post(
        cfg.google_token_url,
        data={
            "client_id": cfg.youtube_client_id,
            "client_secret": cfg.youtube_client_secret.get_secret_value(),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    if resp.status_code >= 400:
        raise ProviderError(f"YouTube token refresh failed (HTTP {resp.status_code}).")
    data = resp.json()
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise ProviderError("YouTube refresh returned no access_token.")
    return {
        "access_token": access_token,
        "refresh_token": str(data["refresh_token"]) if data.get("refresh_token") else None,
        "access_expires_at": _expires_at_from_seconds(data.get("expires_in")),
    }


async def exchange_facebook_code(
    client: httpx.AsyncClient,
    cfg: AuthServerSettings,
    *,
    code: str,
    redirect_uri: str,
) -> dict[str, Any]:
    ver = cfg.meta_graph_version
    base = cfg.meta_graph_base.rstrip("/")
    tok_resp = await client.get(
        f"{base}/{ver}/oauth/access_token",
        params={
            "client_id": cfg.meta_app_id,
            "client_secret": cfg.meta_app_secret.get_secret_value(),
            "redirect_uri": redirect_uri,
            "code": code,
        },
    )
    if tok_resp.status_code >= 400:
        raise ProviderError(f"Facebook token exchange failed (HTTP {tok_resp.status_code}).")
    short_tok = str(tok_resp.json().get("access_token") or "")
    if not short_tok:
        raise ProviderError("Facebook token exchange returned no access_token.")

    ll_resp = await client.get(
        f"{base}/{ver}/oauth/access_token",
        params={
            "grant_type": "fb_exchange_token",
            "client_id": cfg.meta_app_id,
            "client_secret": cfg.meta_app_secret.get_secret_value(),
            "fb_exchange_token": short_tok,
        },
    )
    if ll_resp.status_code >= 400:
        raise ProviderError(f"Facebook long-lived exchange failed (HTTP {ll_resp.status_code}).")
    ll_data = ll_resp.json()
    user_token = str(ll_data.get("access_token") or short_tok)
    expires_at = _expires_at_from_seconds(ll_data.get("expires_in"))

    me_resp = await client.get(
        f"{base}/{ver}/me",
        params={"fields": "id,name", "access_token": user_token},
    )
    if me_resp.status_code >= 400:
        raise ProviderError(f"Failed to read Facebook profile (HTTP {me_resp.status_code}).")
    me = me_resp.json()
    pages = await fetch_all_facebook_pages(client, cfg, user_token)
    scopes = "pages_show_list pages_read_engagement pages_manage_posts"
    if cfg.meta_include_comments_scope:
        scopes += " pages_manage_engagement"
    if cfg.meta_include_business_scope:
        scopes += " business_management"
    return {
        "external_id": str(me["id"]),
        "display_name": str(me.get("name") or me["id"]),
        "avatar_url": None,
        "scopes": scopes,
        "access_token": user_token,
        "refresh_token": None,
        "access_expires_at": expires_at,
        "pages": pages,
    }


def _is_allowed_graph_next(next_url: str, configured_base: str) -> bool:
    parsed_next = urlparse(next_url)
    parsed_base = urlparse(configured_base)
    return parsed_next.scheme == parsed_base.scheme and parsed_next.netloc == parsed_base.netloc


async def _fetch_paginated_fb_edge(
    client: httpx.AsyncClient,
    *,
    initial_url: str,
    base: str,
    user_access_token: str,
    pages: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    next_url: str | None = initial_url
    params: dict[str, str] | None = {
        "fields": "id,name,category,tasks,access_token",
        "limit": "100",
        "access_token": user_access_token,
    }
    for _ in range(MAX_FB_PAGE_CURSOR_HOPS):
        if not next_url:
            break
        resp = await client.get(next_url, params=params)
        params = None  # Subsequent cursor URL already carries query params.
        if resp.status_code >= 400:
            raise ProviderError(f"Failed to list Facebook Pages (HTTP {resp.status_code}).")
        payload = resp.json()
        for row in payload.get("data") or []:
            pid = str(row.get("id") or "")
            ptok = str(row.get("access_token") or "")
            if not pid or not ptok or pid in seen_ids:
                continue
            seen_ids.add(pid)
            pages.append(
                {
                    "page_id": pid,
                    "name": str(row.get("name") or pid),
                    "category": str(row.get("category") or ""),
                    "tasks": list(row.get("tasks") or []),
                    "access_token": ptok,
                }
            )
        paging = payload.get("paging") or {}
        raw_next = paging.get("next")
        if isinstance(raw_next, str) and raw_next and _is_allowed_graph_next(raw_next, base):
            next_url = raw_next
        else:
            break


async def fetch_all_facebook_pages(
    client: httpx.AsyncClient, cfg: AuthServerSettings, user_access_token: str
) -> list[dict[str, Any]]:
    """Auto-list ALL Facebook Pages (personal + Business Portfolio when enabled)."""
    ver = cfg.meta_graph_version
    base = cfg.meta_graph_base.rstrip("/")
    pages: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    await _fetch_paginated_fb_edge(
        client,
        initial_url=f"{base}/{ver}/me/accounts",
        base=base,
        user_access_token=user_access_token,
        pages=pages,
        seen_ids=seen_ids,
    )

    if cfg.meta_include_business_scope:
        biz_resp = await client.get(
            f"{base}/{ver}/me/businesses",
            params={"fields": "id,name", "limit": "100", "access_token": user_access_token},
        )
        if biz_resp.status_code == 200:
            for biz in biz_resp.json().get("data") or []:
                biz_id = str(biz.get("id") or "")
                if not biz_id:
                    continue
                for edge in ("owned_pages", "client_pages"):
                    try:
                        await _fetch_paginated_fb_edge(
                            client,
                            initial_url=f"{base}/{ver}/{biz_id}/{edge}",
                            base=base,
                            user_access_token=user_access_token,
                            pages=pages,
                            seen_ids=seen_ids,
                        )
                    except ProviderError:
                        continue
    return pages


async def fetch_meta_app_roles_readonly(
    client: httpx.AsyncClient, cfg: AuthServerSettings
) -> list[dict[str, Any]]:
    """Read-only GET /{app-id}/roles using an app access token (Meta forbids POST/DELETE)."""
    app_id = cfg.meta_app_id
    app_secret = cfg.meta_app_secret.get_secret_value()
    if not app_id or not app_secret:
        raise ProviderError("META_APP_ID and META_APP_SECRET are not configured.")
    base = cfg.meta_graph_base.rstrip("/")
    resp = await client.get(
        f"{base}/{cfg.meta_graph_version}/{app_id}/roles",
        params={"access_token": f"{app_id}|{app_secret}"},
    )
    if resp.status_code >= 400:
        raise ProviderError(f"Meta roles lookup failed (HTTP {resp.status_code}).")
    data = resp.json().get("data") or []
    return [
        {"user": str(r.get("user") or ""), "role": str(r.get("role") or "")}
        for r in data
    ]


def _check_tiktok_err(payload: dict[str, Any]) -> None:
    err = payload.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "")
        if code and code != "ok":
            msg = str(err.get("message") or code)
            raise ProviderError(f"TikTok API error ({code}): {msg}")
    elif isinstance(err, str) and err and err != "ok":
        raise ProviderError(f"TikTok API error ({err}).")


async def exchange_tiktok_code(
    client: httpx.AsyncClient,
    cfg: AuthServerSettings,
    *,
    code: str,
    redirect_uri: str,
    verifier: str,
) -> dict[str, Any]:
    base = cfg.tiktok_api_base.rstrip("/")
    resp = await client.post(
        f"{base}/v2/oauth/token/",
        data={
            "client_key": cfg.tiktok_client_key,
            "client_secret": cfg.tiktok_client_secret.get_secret_value(),
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if resp.status_code >= 400:
        raise ProviderError(f"TikTok token exchange failed (HTTP {resp.status_code}).")
    data = resp.json()
    _check_tiktok_err(data)
    access_token = str(data.get("access_token") or "")
    open_id = str(data.get("open_id") or "")
    if not access_token or not open_id:
        raise ProviderError("TikTok token exchange returned incomplete credentials.")

    display_name = open_id
    avatar_url: str | None = None
    prof = await client.get(
        f"{base}/v2/user/info/",
        params={"fields": "open_id,display_name,avatar_url"},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if prof.status_code == 200:
        pdata = prof.json()
        user_obj = (pdata.get("data") or {}).get("user") or {}
        if user_obj.get("display_name"):
            display_name = str(user_obj["display_name"])
        if user_obj.get("avatar_url"):
            avatar_url = str(user_obj["avatar_url"])

    return {
        "external_id": open_id,
        "display_name": display_name,
        "avatar_url": avatar_url,
        "scopes": str(data.get("scope") or "user.info.basic video.upload"),
        "access_token": access_token,
        "refresh_token": str(data["refresh_token"]) if data.get("refresh_token") else None,
        "access_expires_at": _expires_at_from_seconds(data.get("expires_in")),
    }


async def refresh_tiktok_token(
    client: httpx.AsyncClient, cfg: AuthServerSettings, refresh_token: str
) -> dict[str, Any]:
    base = cfg.tiktok_api_base.rstrip("/")
    resp = await client.post(
        f"{base}/v2/oauth/token/",
        data={
            "client_key": cfg.tiktok_client_key,
            "client_secret": cfg.tiktok_client_secret.get_secret_value(),
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if resp.status_code >= 400:
        raise ProviderError(f"TikTok token refresh failed (HTTP {resp.status_code}).")
    data = resp.json()
    _check_tiktok_err(data)
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise ProviderError("TikTok refresh returned no access_token.")
    return {
        "access_token": access_token,
        "refresh_token": str(data["refresh_token"]) if data.get("refresh_token") else None,
        "access_expires_at": _expires_at_from_seconds(data.get("expires_in")),
    }


async def query_tiktok_creator_info(
    client: httpx.AsyncClient, cfg: AuthServerSettings, access_token: str
) -> dict[str, Any]:
    """Call TikTok official creator_info/query required before Direct Post UX."""
    base = cfg.tiktok_api_base.rstrip("/")
    resp = await client.post(
        f"{base}/v2/post/publish/creator_info/query/",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={},
    )
    if resp.status_code >= 400:
        raise ProviderError(f"TikTok creator_info failed (HTTP {resp.status_code}).")
    payload = resp.json()
    _check_tiktok_err(payload)
    info = payload.get("data")
    if not isinstance(info, dict):
        raise ProviderError("TikTok creator_info returned unexpected payload.")
    return info
