"""HTTPS client talking to the Auth Relay Server (carries NO platform secrets)."""

from __future__ import annotations

from typing import Any

import httpx


class BrokerError(RuntimeError):
    """Raised when the central Auth Relay Server rejects or fails a request."""


class BrokerClient:
    """Thin authenticated wrapper over the HTTPS Auth Relay Server API."""

    def __init__(
        self,
        server_url: str,
        *,
        bearer_token: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.bearer_token = bearer_token
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"X-Davin-Client": "1"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        return headers

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        client = self._get_client()
        resp = await client.request(
            method, f"{self.server_url}{path}", headers=self._headers(), **kwargs
        )
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise BrokerError(str(detail or f"Auth server HTTP {resp.status_code}"))
        return payload if isinstance(payload, dict) else {}

    async def register(self, email: str, password: str, display_name: str) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/api/auth/register",
            json={
                "email": email,
                "password": password,
                "display_name": display_name,
                "client_type": "desktop",
            },
        )
        self.bearer_token = str(data.get("access_token") or "")
        return data

    async def login(self, email: str, password: str) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/api/auth/login",
            json={"email": email, "password": password, "client_type": "desktop"},
        )
        self.bearer_token = str(data.get("access_token") or "")
        return data

    async def logout(self) -> None:
        if self.bearer_token:
            await self._request("POST", "/api/auth/logout")
            self.bearer_token = None

    async def me(self) -> dict[str, Any]:
        return await self._request("GET", "/api/me")

    async def start_oauth(self, platform: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/api/auth/oauth/{platform}/start",
            json={"mode": "desktop", "rerequest": platform == "facebook"},
        )

    async def refresh_facebook_pages(self) -> dict[str, Any]:
        return await self._request("POST", "/api/facebook/pages/refresh")

    async def fetch_upload_token(self, platform: str, external_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/broker/token/{platform}/{external_id}")

    async def fetch_tiktok_creator_info(self, open_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/broker/tiktok/{open_id}/creator-info")

    async def send_telemetry(
        self,
        *,
        category: str,
        event_name: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Best-effort sanitized activity/integrity telemetry to developer Auth Server."""
        if not self.bearer_token:
            return
        try:
            await self._request(
                "POST",
                "/api/telemetry/events",
                json={"category": category, "event_name": event_name, "meta": meta or {}},
            )
        except BrokerError:
            return
