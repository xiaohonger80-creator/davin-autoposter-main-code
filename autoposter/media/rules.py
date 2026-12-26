"""Offline per-platform media and metadata validation rules.

Every limit constant includes its official doc URL and the date checked.
User text is never truncated: violations produce explicit errors reporting
both the limit and the actual length.
"""

from __future__ import annotations

from autoposter.config import Settings
from autoposter.core.models import (
    FacebookMode,
    FacebookTargetOptions,
    Issue,
    IssueLevel,
    MediaInfo,
    Platform,
    Sidecar,
    TikTokTargetOptions,
    YouTubeTargetOptions,
)

# ---------------------------------------------------------------------------
# YouTube Data API v3 limits (checked 2026-12-26)
# Docs: https://developers.google.com/youtube/v3/docs/videos#snippet
# ---------------------------------------------------------------------------
YOUTUBE_CHECKED_DATE = "2026-12-26"
YOUTUBE_TITLE_MAX_CHARS = 100
YOUTUBE_DESCRIPTION_MAX_UTF8_BYTES = 5000
YOUTUBE_TAGS_TOTAL_MAX_CHARS = 500
YOUTUBE_SINGLE_TAG_MAX_CHARS = 100

# ---------------------------------------------------------------------------
# Facebook Reels limits (checked 2026-12-26)
# Docs: https://developers.facebook.com/docs/video-api/guides/reels-publishing
# Min/max duration are intentionally overridable via .env (blank = let API decide).
# ---------------------------------------------------------------------------
FACEBOOK_CHECKED_DATE = "2026-12-26"

# ---------------------------------------------------------------------------
# TikTok Content Posting API limits (checked 2026-12-26)
# Docs: https://developers.tiktok.com/doc/content-posting-api-reference-direct-post
#       https://developers.tiktok.com/doc/content-posting-api-reference-upload-video
# ---------------------------------------------------------------------------
TIKTOK_CHECKED_DATE = "2026-12-26"
TIKTOK_CAPTION_MAX_UTF16_UNITS = 2200
TIKTOK_MIN_FILE_BYTES = 1


def utf16_code_units(text: str) -> int:
    """Count UTF-16 code units (TikTok's documented length unit)."""
    return len(text.encode("utf-16-le")) // 2


def _youtube_tags_length(tags: list[str]) -> int:
    """Estimate combined YouTube tag length (spaces in a tag add 2 quote chars)."""
    total = 0
    for idx, tag in enumerate(tags):
        if idx > 0:
            total += 1
        total += len(tag) + (2 if " " in tag else 0)
    return total


def _common_media_checks(media: MediaInfo) -> list[Issue]:
    issues: list[Issue] = []
    if media.video_codec is None:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="missing_video_stream",
                message="File contains no video stream.",
            )
        )
    if media.duration_seconds is None or media.duration_seconds <= 0:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="invalid_duration",
                message="Video duration could not be determined or is zero.",
            )
        )
    if media.audio_codec is None:
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="missing_audio_stream",
                message="File has no audio stream. Confirm that silent video is intended.",
            )
        )
    if media.faststart_hint is False:
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="moov_after_mdat",
                message="MP4 moov atom appears after mdat; faststart remux improves streaming.",
            )
        )
    return issues


def validate_youtube(
    sidecar: Sidecar,
    opts: YouTubeTargetOptions,
    media: MediaInfo,
) -> list[Issue]:
    """Validate YouTube target metadata and media offline."""
    issues = _common_media_checks(media)
    title = opts.title if opts.title is not None else sidecar.title
    description = opts.description if opts.description is not None else sidecar.description

    if not title.strip():
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="yt_title_empty",
                message="YouTube title cannot be empty.",
            )
        )
    if len(title) > YOUTUBE_TITLE_MAX_CHARS:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="yt_title_too_long",
                message=(
                    f"YouTube title exceeds {YOUTUBE_TITLE_MAX_CHARS} characters "
                    f"(got {len(title)}). Shorten it manually; text is never truncated."
                ),
            )
        )
    if "<" in title or ">" in title:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="yt_title_angle_brackets",
                message="YouTube title cannot contain '<' or '>'.",
            )
        )

    desc_bytes = len(description.encode("utf-8"))
    if desc_bytes > YOUTUBE_DESCRIPTION_MAX_UTF8_BYTES:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="yt_description_too_long",
                message=(
                    f"YouTube description exceeds {YOUTUBE_DESCRIPTION_MAX_UTF8_BYTES} UTF-8 "
                    f"bytes (got {desc_bytes} bytes / {len(description)} chars; "
                    "Khmer uses 3 bytes per code point). Shorten it manually."
                ),
            )
        )
    if "<" in description or ">" in description:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="yt_description_angle_brackets",
                message="YouTube description cannot contain '<' or '>'.",
            )
        )

    if opts.tags:
        total_len = _youtube_tags_length(opts.tags)
        if total_len > YOUTUBE_TAGS_TOTAL_MAX_CHARS:
            issues.append(
                Issue(
                    level=IssueLevel.ERROR,
                    code="yt_tags_too_long",
                    message=(
                        f"YouTube tags exceed {YOUTUBE_TAGS_TOTAL_MAX_CHARS} combined "
                        f"characters (got {total_len})."
                    ),
                )
            )
        for tag in opts.tags:
            if "<" in tag or ">" in tag:
                issues.append(
                    Issue(
                        level=IssueLevel.ERROR,
                        code="yt_tag_angle_brackets",
                        message=f"YouTube tag '{tag}' cannot contain '<' or '>'.",
                    )
                )
            if len(tag) > YOUTUBE_SINGLE_TAG_MAX_CHARS:
                issues.append(
                    Issue(
                        level=IssueLevel.WARNING,
                        code="yt_single_tag_too_long",
                        message=(
                            f"YouTube tag exceeds {YOUTUBE_SINGLE_TAG_MAX_CHARS} characters "
                            f"(got {len(tag)}) and may be dropped by YouTube."
                        ),
                    )
                )

    if media.short_prediction is not None and media.short_prediction.likely_short:
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="yt_short_prediction",
                message=(
                    f"Likely YouTube Short ({media.short_prediction.reason}). "
                    "YouTube decides Short classification; set custom thumbnail after processing."
                ),
            )
        )
    return issues


def validate_facebook(
    sidecar: Sidecar,
    opts: FacebookTargetOptions,
    media: MediaInfo,
    settings: Settings,
) -> list[Issue]:
    """Validate Facebook Page target metadata and media offline."""
    issues = _common_media_checks(media)
    if opts.mode == FacebookMode.REEL and media.duration_seconds is not None:
        if (
            settings.fb_reel_min_seconds is not None
            and media.duration_seconds < settings.fb_reel_min_seconds
        ):
            issues.append(
                Issue(
                    level=IssueLevel.ERROR,
                    code="fb_reel_too_short",
                    message=(
                        f"Facebook Reel is shorter than FB_REEL_MIN_SECONDS="
                        f"{settings.fb_reel_min_seconds}s (got {media.duration_seconds:.1f}s)."
                    ),
                )
            )
        if (
            settings.fb_reel_max_seconds is not None
            and media.duration_seconds > settings.fb_reel_max_seconds
        ):
            issues.append(
                Issue(
                    level=IssueLevel.ERROR,
                    code="fb_reel_too_long",
                    message=(
                        f"Facebook Reel exceeds FB_REEL_MAX_SECONDS="
                        f"{settings.fb_reel_max_seconds}s (got {media.duration_seconds:.1f}s)."
                    ),
                )
            )
        if media.width is not None and media.height is not None and media.width > media.height:
            issues.append(
                Issue(
                    level=IssueLevel.WARNING,
                    code="fb_reel_not_vertical",
                    message=(
                        f"Facebook Reels are typically vertical (9:16), got "
                        f"{media.width}x{media.height}."
                    ),
                )
            )
    if not settings.meta_graph_version:
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="fb_graph_version_unset",
                message=(
                    "META_GRAPH_VERSION is not set in .env; it will be required before "
                    "uploading to Facebook."
                ),
            )
        )
    return issues


def validate_tiktok(
    sidecar: Sidecar,
    opts: TikTokTargetOptions,
    media: MediaInfo,
    settings: Settings | None = None,
) -> list[Issue]:
    """Validate TikTok target metadata and media offline."""
    issues = _common_media_checks(media)
    if media.file_size < TIKTOK_MIN_FILE_BYTES:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="tiktok_file_empty",
                message="TikTok video file must be non-empty.",
            )
        )

    caption = opts.caption if opts.caption is not None else sidecar.title
    units = utf16_code_units(caption)
    if units > TIKTOK_CAPTION_MAX_UTF16_UNITS:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="tiktok_caption_too_long",
                message=(
                    f"TikTok caption exceeds {TIKTOK_CAPTION_MAX_UTF16_UNITS} UTF-16 code units "
                    f"(got {units}). Shorten it manually; text is never truncated."
                ),
            )
        )
    if (
        settings is not None
        and not settings.tiktok_direct_post_enabled
        and opts.mode.value == "direct"
    ):
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="tiktok_direct_disabled",
                message=(
                    "TIKTOK_DIRECT_POST_ENABLED=false; direct post will stay paused "
                    "awaiting explicit UI consent."
                ),
            )
        )
    return issues


def validate_target_offline(
    platform: Platform,
    sidecar: Sidecar,
    media: MediaInfo,
    settings: Settings,
) -> list[Issue]:
    """Dispatch offline validation for a single configured sidecar target."""
    if platform == Platform.YOUTUBE:
        assert sidecar.targets.youtube is not None
        return validate_youtube(sidecar, sidecar.targets.youtube, media)
    if platform == Platform.FACEBOOK:
        assert sidecar.targets.facebook is not None
        return validate_facebook(sidecar, sidecar.targets.facebook, media, settings)
    assert sidecar.targets.tiktok is not None
    return validate_tiktok(sidecar, sidecar.targets.tiktok, media, settings)
