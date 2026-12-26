"""Notifier protocol and fault-isolated fan-out dispatcher."""

from __future__ import annotations

import logging
from typing import Protocol

from autoposter.core.models import TargetRecord

log = logging.getLogger(__name__)


class Notifier(Protocol):
    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None: ...


class MultiNotifier:
    """Calls every configured notifier; failures are logged and never affect jobs."""

    def __init__(self, notifiers: list[Notifier]) -> None:
        self._notifiers = notifiers

    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None:
        for notifier in self._notifiers:
            try:
                await notifier.send(event, message, target)
            except Exception as exc:
                log.warning("Notifier %s failed: %s", type(notifier).__name__, exc)
