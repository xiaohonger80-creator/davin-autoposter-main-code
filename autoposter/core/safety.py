"""Safe Mode enforcement and explicit cross-platform privacy mapping."""

from __future__ import annotations

from autoposter.config import Settings
from autoposter.core.models import (
    Issue,
    IssueLevel,
    Platform,
    Privacy,
    TikTokMode,
)


def is_safe_mode(settings: Settings, *, production_mode_setting: bool = False) -> bool:
    """Safe Mode is active unless SAFE_MODE_LOCK=false AND UI production_mode=true."""
    return settings.safe_mode_lock or not production_mode_setting


def resolve_effective_privacy(
    platform: Platform,
    requested: Privacy,
    *,
    safe_mode: bool,
    target_privacy: str | None = None,
    tiktok_mode: TikTokMode = TikTokMode.DRAFT,
) -> tuple[str, list[Issue]]:
    """Map requested privacy to the exact platform value, clamping for Safe Mode.

    Platform mapping (section 1.4 of architecture doc):
    - YouTube: draft->private, private->private, unlisted->unlisted, public->public
      (Safe Mode forces public -> private; YouTube must always receive privacyStatus).
    - Facebook Page: draft/private/unlisted -> draft (with warning for unlisted),
      public -> published (Safe Mode forces draft).
    - TikTok draft: always inbox.
    - TikTok direct: only SELF_ONLY when Safe Mode is active; public choices require
      production mode + explicit UI consent.
    """
    issues: list[Issue] = []
    desired = Privacy(target_privacy) if target_privacy is not None else requested

    if platform == Platform.YOUTUBE:
        mapped = "private" if desired in {Privacy.DRAFT, Privacy.PRIVATE} else desired.value
        if safe_mode and mapped == "public":
            mapped = "private"
            issues.append(
                Issue(
                    level=IssueLevel.WARNING,
                    code="safe_mode_downgrade",
                    message=(
                        "Safe Mode is active: YouTube privacy downgraded from public to private."
                    ),
                )
            )
        return mapped, issues

    if platform == Platform.FACEBOOK:
        if desired == Privacy.UNLISTED:
            issues.append(
                Issue(
                    level=IssueLevel.WARNING,
                    code="fb_unlisted_to_draft",
                    message=(
                        "Facebook Pages have no unlisted visibility; mapped to draft "
                        "to avoid publishing publicly."
                    ),
                )
            )
            return "DRAFT", issues
        if desired in {Privacy.DRAFT, Privacy.PRIVATE}:
            return "DRAFT", issues
        if safe_mode:
            issues.append(
                Issue(
                    level=IssueLevel.WARNING,
                    code="safe_mode_downgrade",
                    message="Safe Mode is active: Facebook Page post downgraded to DRAFT.",
                )
            )
            return "DRAFT", issues
        return "PUBLISHED", issues

    # TikTok
    if tiktok_mode == TikTokMode.DRAFT:
        if desired == Privacy.PUBLIC:
            issues.append(
                Issue(
                    level=IssueLevel.WARNING,
                    code="tiktok_draft_inbox",
                    message=(
                        "TikTok draft mode always delivers to your TikTok inbox "
                        "(finish and publish in the TikTok app)."
                    ),
                )
            )
        return "inbox", issues

    if desired in {Privacy.DRAFT, Privacy.UNLISTED}:
        issues.append(
            Issue(
                level=IssueLevel.ERROR,
                code="tiktok_direct_invalid_privacy",
                message=(
                    f"TikTok direct post does not support '{desired.value}'. "
                    "Use draft mode for inbox delivery, or choose private/public in production."
                ),
            )
        )
        return "SELF_ONLY", issues

    if safe_mode and desired == Privacy.PUBLIC:
        issues.append(
            Issue(
                level=IssueLevel.WARNING,
                code="safe_mode_downgrade",
                message="Safe Mode is active: TikTok direct post downgraded to SELF_ONLY.",
            )
        )
        return "SELF_ONLY", issues

    if desired == Privacy.PRIVATE:
        return "SELF_ONLY", issues

    return "user_choice", issues


def assert_not_public_in_safe_mode(
    platform: Platform,
    effective_privacy: str,
    *,
    safe_mode: bool,
) -> None:
    """Defense-in-depth guard called independently by adapters before sending."""
    if not safe_mode:
        return
    public_values = {
        Platform.YOUTUBE: {"public"},
        Platform.FACEBOOK: {"PUBLISHED", "published"},
        Platform.TIKTOK: {"PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"},
    }
    if effective_privacy in public_values[platform]:
        raise PermissionError(
            f"Refused to send public request to {platform.value} "
            f"(effective_privacy={effective_privacy!r}) while Safe Mode is active."
        )
