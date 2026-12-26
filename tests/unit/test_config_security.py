"""Configuration validation, redaction, and network-path guard tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from autoposter.config import FfmpegMode, Settings
from autoposter.logging_setup import clear_registered_secrets, redact_text, register_secret
from autoposter.paths import is_network_path


def test_blank_env_values_treated_as_unset(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "DATA_DIR=data",
                "MAX_CONCURRENT_UPLOADS=",
                "CHUNK_SIZE_MB=   ",
                "FFMPEG_MODE=",
                "API_KEY=",
                "META_GRAPH_VERSION=",
                "FB_REEL_MIN_SECONDS=",
                "YOUTUBE_CLIENT_SECRET=",
            ]
        ),
        encoding="utf-8",
    )
    cfg = Settings(_env_file=env_file)
    assert cfg.max_concurrent_uploads is None
    assert cfg.chunk_size_mb is None
    assert cfg.ffmpeg_mode is None
    assert cfg.api_key is None
    assert cfg.meta_graph_version is None
    assert cfg.fb_reel_min_seconds is None
    assert cfg.youtube_client_secret is None


def test_non_loopback_bind_requires_long_api_key() -> None:
    with pytest.raises(ValidationError, match="API_KEY"):
        Settings(_env_file=None, web_host="0.0.0.0")
    with pytest.raises(ValidationError, match="API_KEY"):
        Settings(_env_file=None, web_host="192.168.1.50", api_key="too-short")
    ok = Settings(_env_file=None, web_host="192.168.1.50", api_key="a" * 32)
    assert ok.web_host == "192.168.1.50"


def test_invalid_tz_and_graph_version_and_unknown_field_rejected() -> None:
    with pytest.raises(ValidationError, match="DISPLAY_TZ"):
        Settings(_env_file=None, display_tz="Mars/Olympus")
    with pytest.raises(ValidationError, match="META_GRAPH_VERSION"):
        Settings(_env_file=None, meta_graph_version="22.0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, unknown_setting="boom")  # type: ignore[call-arg]
    assert Settings(_env_file=None, ffmpeg_mode="remux").ffmpeg_mode == FfmpegMode.REMUX


def test_secret_redaction_and_config_dump() -> None:
    clear_registered_secrets()
    try:
        fake_secret = "SUPER_SECRET_TOKEN_987654321"
        cfg = Settings(
            _env_file=None,
            api_key="K" * 40,
            youtube_client_secret=fake_secret,
        )
        dumped = cfg.redacted_dict()
        assert dumped["youtube_client_secret"] == "***"
        assert dumped["api_key"] == "***"
        assert fake_secret not in str(dumped)

        register_secret(fake_secret)
        sample = (
            f"POST https://example.com/upload?upload_id=xyz&token=abc "
            f"Authorization: Bearer abcdef123456 body={fake_secret} code=oauth_code_123"
        )
        scrubbed = redact_text(sample)
        assert fake_secret not in scrubbed
        assert "abcdef123456" not in scrubbed
        assert "oauth_code_123" not in scrubbed
        assert "upload_id=xyz" not in scrubbed
    finally:
        clear_registered_secrets()


@pytest.mark.parametrize(
    "raw_path",
    [
        r"\\server\share\data",
        "//server/share/data",
        r"\\?\UNC\server\share\data",
    ],
)
def test_unc_paths_detected_as_network(raw_path: str) -> None:
    assert is_network_path(Path(raw_path)) is True
