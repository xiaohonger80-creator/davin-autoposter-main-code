"""Application configuration loaded from environment and UTF-8 .env."""

from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from autoposter.paths import resolve_path

MIN_API_KEY_LENGTH = 32
_GRAPH_VERSION_RE = re.compile(r"^v\d+\.\d+$")


class ProfileChoice(StrEnum):
    AUTO = "auto"
    LOW = "low"
    BALANCED = "balanced"
    HIGH = "high"


class FfmpegMode(StrEnum):
    PROBE_ONLY = "probe_only"
    REMUX = "remux"
    AUTO_HWACCEL = "auto_hwaccel"


class MissedPolicy(StrEnum):
    SKIP = "skip"
    POST_WITH_DELAY_STAGGER = "post_with_delay_stagger"
    REQUIRE_MANUAL_CONFIRM = "require_manual_confirm"


class UiLang(StrEnum):
    EN = "en"
    KM = "km"


def is_loopback_host(host: str) -> bool:
    """Return True if host refers strictly to loopback."""
    cleaned = host.strip().lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


class Settings(BaseSettings):
    """Typed runtime settings with strict .env validation and secret masking."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        case_sensitive=False,
    )

    # App
    data_dir: Path = Path("data")
    inbox_dir: Path = Path("inbox")
    display_tz: str = "Asia/Phnom_Penh"
    ui_lang: UiLang = UiLang.EN
    log_level: str = "INFO"

    # Safety
    safe_mode_lock: bool = True
    dry_run: bool = False

    # Web server
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    api_key: SecretStr | None = None
    allowed_hosts: str = "127.0.0.1,localhost"

    # Performance
    profile: ProfileChoice = ProfileChoice.AUTO
    max_concurrent_uploads: int | None = None
    chunk_size_mb: int | None = None
    ffmpeg_mode: FfmpegMode | None = None
    ffprobe_path: str | None = None
    ffmpeg_path: str | None = None
    min_free_disk_mb: int = 2048

    # Scheduler
    poll_seconds: int = 5
    missed_grace_minutes: int = 15
    missed_policy: MissedPolicy = MissedPolicy.REQUIRE_MANUAL_CONFIRM
    missed_stagger_minutes: int = 20
    max_retries: int = 6
    watch_settle_seconds: int = 10

    # YouTube
    youtube_client_id: str | None = None
    youtube_client_secret: SecretStr | None = None
    youtube_daily_upload_soft_limit: int | None = None

    # Facebook
    meta_app_id: str | None = None
    meta_app_secret: SecretStr | None = None
    meta_graph_version: str | None = None
    meta_redirect_host: str = "localhost"
    fb_reel_min_seconds: int | None = None
    fb_reel_max_seconds: int | None = None

    # TikTok
    tiktok_client_key: str | None = None
    tiktok_client_secret: SecretStr | None = None
    tiktok_direct_post_enabled: bool = False

    # Notifications
    notify_desktop: bool = True
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    # Optional fallback
    playwright_enabled: bool = False
    playwright_profile_dir: Path = Path("data/browser-profile")

    @field_validator(
        "api_key",
        "max_concurrent_uploads",
        "chunk_size_mb",
        "ffmpeg_mode",
        "ffprobe_path",
        "ffmpeg_path",
        "youtube_client_id",
        "youtube_client_secret",
        "youtube_daily_upload_soft_limit",
        "meta_app_id",
        "meta_app_secret",
        "meta_graph_version",
        "fb_reel_min_seconds",
        "fb_reel_max_seconds",
        "tiktok_client_key",
        "tiktok_client_secret",
        "telegram_bot_token",
        "telegram_chat_id",
        mode="before",
    )
    @classmethod
    def _blank_as_unset(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("display_tz")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"Unknown DISPLAY_TZ '{value}'. Install tzdata and use an IANA name "
                "such as Asia/Phnom_Penh or UTC."
            ) from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Invalid LOG_LEVEL '{value}'. Use DEBUG, INFO, WARNING, or ERROR.")
        return level

    @field_validator("web_port")
    @classmethod
    def _validate_port(cls, value: int) -> int:
        if not (1 <= value <= 65535):
            raise ValueError(f"WEB_PORT must be between 1 and 65535 (got {value}).")
        return value

    @field_validator("max_concurrent_uploads")
    @classmethod
    def _validate_concurrency(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("MAX_CONCURRENT_UPLOADS must be at least 1.")
        return value

    @field_validator("chunk_size_mb")
    @classmethod
    def _validate_chunk_size(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("CHUNK_SIZE_MB must be at least 1.")
        return value

    @field_validator("min_free_disk_mb", "poll_seconds", "missed_grace_minutes", "max_retries")
    @classmethod
    def _validate_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("Numeric scheduler/disk settings must be non-negative.")
        return value

    @field_validator("missed_stagger_minutes", "watch_settle_seconds")
    @classmethod
    def _validate_positive_or_zero(cls, value: int) -> int:
        if value < 0:
            raise ValueError("Duration settings must be non-negative.")
        return value

    @field_validator("meta_graph_version")
    @classmethod
    def _validate_graph_version(cls, value: str | None) -> str | None:
        if value is not None and not _GRAPH_VERSION_RE.match(value.strip()):
            raise ValueError(
                f"Invalid META_GRAPH_VERSION '{value}'. Expected format like 'v22.0'."
            )
        return value.strip() if value is not None else None

    @field_validator("fb_reel_min_seconds", "fb_reel_max_seconds")
    @classmethod
    def _validate_reel_bounds(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("FB_REEL_MIN_SECONDS and FB_REEL_MAX_SECONDS must be positive.")
        return value

    @field_validator("youtube_daily_upload_soft_limit")
    @classmethod
    def _validate_quota_limit(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("YOUTUBE_DAILY_UPLOAD_SOFT_LIMIT must be positive.")
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> Settings:
        if not is_loopback_host(self.web_host):
            key_val = self.api_key.get_secret_value() if self.api_key is not None else ""
            if len(key_val) < MIN_API_KEY_LENGTH:
                raise ValueError(
                    f"Binding WEB_HOST to '{self.web_host}' requires API_KEY of at least "
                    f"{MIN_API_KEY_LENGTH} characters. Generate one with: "
                    "python -m autoposter gen-key"
                )
        if (
            self.fb_reel_min_seconds is not None
            and self.fb_reel_max_seconds is not None
            and self.fb_reel_min_seconds > self.fb_reel_max_seconds
        ):
            raise ValueError("FB_REEL_MIN_SECONDS cannot exceed FB_REEL_MAX_SECONDS.")
        return self

    @property
    def resolved_data_dir(self) -> Path:
        return resolve_path(self.data_dir)

    @property
    def resolved_inbox_dir(self) -> Path:
        return resolve_path(self.inbox_dir)

    @property
    def allowed_hosts_list(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip()]

    def secret_values(self) -> tuple[str, ...]:
        """Return non-empty secret strings for log redaction."""
        candidates = (
            self.api_key,
            self.youtube_client_secret,
            self.meta_app_secret,
            self.tiktok_client_secret,
            self.telegram_bot_token,
        )
        values: list[str] = []
        for item in candidates:
            if item is not None:
                raw = item.get_secret_value()
                if len(raw) >= 4:
                    values.append(raw)
        return tuple(values)

    def redacted_dict(self) -> dict[str, Any]:
        """Return a JSON-safe config view with all secret fields masked."""
        data = self.model_dump(mode="json")
        for key in (
            "api_key",
            "youtube_client_secret",
            "meta_app_secret",
            "tiktok_client_secret",
            "telegram_bot_token",
        ):
            val = getattr(self, key)
            data[key] = "***" if val is not None else None
        return data
