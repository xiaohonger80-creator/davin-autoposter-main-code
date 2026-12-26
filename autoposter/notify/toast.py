"""Optional Windows toast notification backend (no extra dependency required)."""

from __future__ import annotations

import asyncio
import sys

from autoposter.core.models import TargetRecord


def _escape_ps_single(text: str) -> str:
    return text.replace("'", "''")


def _send_windows_toast_sync(title: str, body: str) -> None:
    import subprocess

    safe_title = _escape_ps_single(title[:100])
    safe_body = _escape_ps_single(body[:250])
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$n = $t.GetElementsByTagName('text');"
        f"$n.Item(0).AppendChild($t.CreateTextNode('{safe_title}')) > $null;"
        f"$n.Item(1).AppendChild($t.CreateTextNode('{safe_body}')) > $null;"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($t);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Autoposter')"
        ".Show($toast)"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        timeout=8,
        check=False,
    )


class WindowsToastNotifier:
    """Best-effort desktop toast notification on Windows."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._enabled = enabled and sys.platform == "win32"

    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None:
        if not self._enabled:
            return
        title = f"Autoposter: {event}"
        if target:
            title = f"Autoposter ({target.platform.value}): {event}"
        body = message
        if target and target.options.get("caption"):
            body = f"{message}\n{target.options['caption']}"
        await asyncio.to_thread(_send_windows_toast_sync, title, body)
