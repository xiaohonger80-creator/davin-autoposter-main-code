"""Factory wiring all official platform adapters without DB imports inside adapters."""

from __future__ import annotations

from pathlib import Path

from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings
from autoposter.core.models import Platform
from autoposter.core.schedule import Clock
from autoposter.db import repo
from autoposter.uploaders.base import BaseUploader
from autoposter.uploaders.facebook import FacebookUploader
from autoposter.uploaders.tiktok import TikTokUploader
from autoposter.uploaders.youtube import YouTubeUploader


def build_uploaders(
    settings: Settings,
    token_store: TokenStore,
    db_path: Path,
    *,
    clock: Clock | None = None,
) -> dict[Platform, BaseUploader]:
    """Instantiate official uploaders wired to local API usage counters."""

    def usage_counter(
        platform: Platform, account_id: int, bucket: str, since_utc: str
    ) -> tuple[int, str | None]:
        return repo.query_api_usage_since(
            db_path,
            platform=platform,
            account_id=account_id,
            bucket=bucket,
            since_utc=since_utc,
        )

    return {
        Platform.YOUTUBE: YouTubeUploader(
            settings, token_store, clock=clock, usage_counter=usage_counter
        ),
        Platform.FACEBOOK: FacebookUploader(
            settings, token_store, clock=clock, usage_counter=usage_counter
        ),
        Platform.TIKTOK: TikTokUploader(
            settings, token_store, clock=clock, usage_counter=usage_counter
        ),
    }
