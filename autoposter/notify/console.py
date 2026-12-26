"""Structured log notifier."""

from __future__ import annotations

import logging

from autoposter.core.models import TargetRecord

log = logging.getLogger("autoposter.notify")


class ConsoleNotifier:
    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None:
        prefix = f"[{target.platform.value}:{target.id[:8]}]" if target else "[system]"
        log.info("NOTIFY %s %s %s", event, prefix, message)
