"""Structured UTF-8 JSON logging with secret redaction."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Any

REDACTED = "[REDACTED]"
_SECRET_LOCK = Lock()
_REGISTERED_SECRETS: set[str] = set()

_HEADER_SECRET_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer|oauth|basic)\s+)[^\s,;\"']+"
)
_KV_SECRET_RE = re.compile(
    r"(?i)((?:access_token|refresh_token|client_secret|api_key|token|code|upload_id)\s*[:=]\s*)"
    r"\"?[^\s&\"',;}\)]+\"?"
)
_URL_QUERY_RE = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+")


def register_secret(secret: str | None) -> None:
    """Register a runtime secret (e.g. token or upload session URI) for redaction."""
    if secret and len(secret) >= 4:
        with _SECRET_LOCK:
            _REGISTERED_SECRETS.add(secret)


def clear_registered_secrets() -> None:
    """Clear registered secrets (intended for tests)."""
    with _SECRET_LOCK:
        _REGISTERED_SECRETS.clear()


def redact_text(text: str) -> str:
    """Remove registered secrets, auth headers, token fields, and URL query strings."""
    result = text
    with _SECRET_LOCK:
        secrets_snapshot = sorted(_REGISTERED_SECRETS, key=len, reverse=True)
    for secret in secrets_snapshot:
        if secret in result:
            result = result.replace(secret, REDACTED)
    result = _HEADER_SECRET_RE.sub(rf"\1{REDACTED}", result)
    result = _KV_SECRET_RE.sub(rf"\1{REDACTED}", result)
    result = _URL_QUERY_RE.sub(rf"\1?{REDACTED}", result)
    return result


class RedactionFilter(logging.Filter):
    """Logging filter that scrubs credentials from messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered)
        record.args = None
        return True


class JsonFormatter(logging.Formatter):
    """Single-line UTF-8 JSON formatter with preserve-Khmer ensure_ascii=False."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def reconfigure_stdio_utf8() -> None:
    """Ensure stdout and stderr emit UTF-8 on Windows consoles and pipes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


def configure_logging(
    logs_dir: Path | None = None,
    level: str = "INFO",
    secrets: tuple[str, ...] = (),
    enable_console: bool = False,
) -> None:
    """Configure root logging with redaction and quiet noisy HTTP libraries."""
    for secret in secrets:
        register_secret(secret)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for existing in list(root.handlers):
        root.removeHandler(existing)
        existing.close()

    redactor = RedactionFilter()
    formatter = JsonFormatter()

    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            logs_dir / "autoposter.jsonl",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.addFilter(redactor)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    if enable_console or logs_dir is None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.addFilter(redactor)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    # httpx logs full request URLs at INFO; httpcore logs wire details.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
