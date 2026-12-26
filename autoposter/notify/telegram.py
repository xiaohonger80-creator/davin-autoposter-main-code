"""Optional Telegram Bot notification backend (includes TikTok captions)."""

from __future__ import annotations

import httpx

from autoposter.core.models import TargetRecord
from autoposter.logging_setup import register_secret


class TelegramNotifier:
    """Sends UTF-8 alerts via Telegram Bot API; silently disabled if unconfigured."""

    def __init__(
        self,
        bot_token: str | None,
        chat_id: str | None,
        *,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self._api_base = api_base.rstrip("/")
        if bot_token:
            register_secret(bot_token)

    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None:
        if not self._token or not self._chat_id:
            return
        lines = [f"Autoposter — {event}"]
        if target is not None:
            lines.append(f"Platform: {target.platform.value} | Status: {target.status.value}")
        lines.append(message)
        if target is not None and target.options.get("caption"):
            lines.append(f"\nCaption:\n{target.options['caption']}")
        text = "\n".join(lines)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self._api_base}/bot{self._token}/sendMessage",
                json={"chat_id": self._chat_id, "text": text},
            )
            resp.raise_for_status()
