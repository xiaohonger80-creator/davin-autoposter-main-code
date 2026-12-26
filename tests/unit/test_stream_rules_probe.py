"""Chunk planning, async range streaming, offline rules, and ffprobe parsing tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from autoposter.config import Settings
from autoposter.core.models import (
    FacebookMode,
    IssueLevel,
    MediaInfo,
    Sidecar,
)
from autoposter.media.probe import parse_ffprobe_json, predict_youtube_short
from autoposter.media.rules import (
    utf16_code_units,
    validate_facebook,
    validate_tiktok,
    validate_youtube,
)
from autoposter.media.stream import MIB, iter_file_range, plan_tiktok, plan_youtube


@pytest.mark.parametrize(
    ("size", "want_mib"),
    [
        (1, 4),
        (4 * MIB, 4),
        (4 * MIB + 1, 4),
        (10 * MIB, 4),
        (64 * MIB, 32),
    ],
)
def test_plan_youtube_contiguous_and_256k_aligned(size: int, want_mib: int) -> None:
    ranges = plan_youtube(size, want_mib)
    assert ranges[0][0] == 0
    assert ranges[-1][1] == size
    for i, (start, end) in enumerate(ranges):
        assert end > start
        if i > 0:
            assert start == ranges[i - 1][1]
        if i < len(ranges) - 1:
            assert (end - start) % (256 * 1024) == 0


@pytest.mark.parametrize(
    ("size", "want_mib", "expected_count"),
    [
        (3_000_000, 4, 1),     # under 6 MB -> 1 whole chunk
        (5_000_000, 4, 1),     # 5 MB -> 1 whole chunk
        (6_000_000, 4, 1),     # exact 6 MB -> 1 chunk
        (11_999_999, 4, 1),    # floor(11.99/6) = 1, last absorbs remainder
        (12_000_000, 4, 2),    # exact 2 chunks
        (17_500_000, 4, 2),    # floor(17.5/6) = 2, last absorbs 5.5 MB remainder
        (64_000_000, 80, 1),   # clamped to 64 MB
        (130_000_000, 64, 2),  # floor(130/64) = 2, last = 66 MB
    ],
)
def test_plan_tiktok_floor_and_contiguous(size: int, want_mib: int, expected_count: int) -> None:
    step, count, ranges = plan_tiktok(size, want_mib)
    assert count == expected_count
    assert len(ranges) == count
    assert ranges[0][0] == 0
    assert ranges[-1][1] == size
    for i, (start, end) in enumerate(ranges):
        assert end > start
        if i > 0:
            assert start == ranges[i - 1][1]
        if i < count - 1:
            assert end - start == step


async def test_iter_file_range_streams_exact_bytes(tmp_path: Path) -> None:
    path = tmp_path / "sample.bin"
    payload = bytes(range(256)) * 100  # 25,600 bytes
    path.write_bytes(payload)

    collected = bytearray()
    async for chunk in iter_file_range(path, 123, 20000, buffer_size=1024):
        assert len(chunk) <= 1024
        collected.extend(chunk)
    assert bytes(collected) == payload[123:20000]


def test_khmer_title_and_description_limits_never_truncated() -> None:
    media = MediaInfo(
        path="x.mp4",
        file_size=1024,
        duration_seconds=30.0,
        width=1080,
        height=1920,
        video_codec="h264",
        audio_codec="aac",
    )
    long_khmer_title = "ក" * 101
    # 1700 Khmer chars = 5100 UTF-8 bytes (> 5000 byte limit)
    long_khmer_desc = "ខ" * 1700
    sidecar = Sidecar.model_validate(
        {
            "schema_version": 1,
            "title": long_khmer_title,
            "description": long_khmer_desc,
            "targets": {"youtube": {"made_for_kids": False, "tags": ["a<b"]}},
        }
    )
    assert sidecar.targets.youtube is not None
    issues = validate_youtube(sidecar, sidecar.targets.youtube, media)
    codes = {i.code for i in issues if i.level == IssueLevel.ERROR}
    assert "yt_title_too_long" in codes
    assert "yt_description_too_long" in codes
    assert "yt_tag_angle_brackets" in codes
    assert len(sidecar.title) == 101  # never truncated


def test_tiktok_utf16_caption_limit_counts_emoji_as_two_units() -> None:
    assert utf16_code_units("🌾") == 2
    media = MediaInfo(
        path="x.mp4",
        file_size=1024,
        duration_seconds=30.0,
        width=1080,
        height=1920,
        video_codec="h264",
        audio_codec="aac",
    )
    sidecar = Sidecar.model_validate(
        {
            "schema_version": 1,
            "title": "ok",
            "targets": {"tiktok": {"mode": "draft", "caption": "🌾" * 1101}},  # 2202 UTF-16 units
        }
    )
    assert sidecar.targets.tiktok is not None
    issues = validate_tiktok(sidecar, sidecar.targets.tiktok, media)
    assert any(i.code == "tiktok_caption_too_long" and "2202" in i.message for i in issues)


def test_facebook_reel_duration_overrides_and_landscape_warning() -> None:
    settings = Settings(_env_file=None, fb_reel_min_seconds=3, fb_reel_max_seconds=90)
    media = MediaInfo(
        path="x.mp4",
        file_size=1024,
        duration_seconds=120.0,
        width=1920,
        height=1080,
        video_codec="h264",
        audio_codec="aac",
    )
    sidecar = Sidecar.model_validate(
        {"schema_version": 1, "title": "t", "targets": {"facebook": {"mode": "reel"}}}
    )
    assert sidecar.targets.facebook is not None
    assert sidecar.targets.facebook.mode == FacebookMode.REEL
    issues = validate_facebook(sidecar, sidecar.targets.facebook, media, settings)
    codes = {i.code for i in issues}
    assert "fb_reel_too_long" in codes
    assert "fb_reel_not_vertical" in codes


def test_parse_ffprobe_rotation_aware_and_short_prediction(tmp_path: Path) -> None:
    payload = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "width": 1920,
                "height": 1080,
                "avg_frame_rate": "30000/1001",
                "side_data_list": [{"rotation": -90}],
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "channels": 2,
                "sample_rate": "48000",
            },
        ],
        "format": {"duration": "45.5", "format_name": "mov,mp4,m4a", "bit_rate": "4000000"},
    }
    info = parse_ffprobe_json(tmp_path / "clip.mp4", 123456, payload)
    # 1920x1080 rotated -90 deg becomes 1080x1920 vertical!
    assert (info.width, info.height) == (1080, 1920)
    assert info.rotation_degrees == 270
    assert info.fps == pytest.approx(29.97, abs=0.01)
    assert info.short_prediction is not None
    assert info.short_prediction.is_prediction is True
    assert info.short_prediction.likely_short is True

    non_short = predict_youtube_short(1920, 1080, 200.0)
    assert non_short is not None
    assert non_short.likely_short is False
