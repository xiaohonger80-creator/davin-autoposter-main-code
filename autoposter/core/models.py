"""Pydantic v2 domain models and enums shared across boundaries."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    """Base model for our own inputs: forbids unknown fields."""

    model_config = ConfigDict(extra="forbid")


class Platform(StrEnum):
    YOUTUBE = "youtube"
    FACEBOOK = "facebook"
    TIKTOK = "tiktok"


class Privacy(StrEnum):
    DRAFT = "draft"
    PRIVATE = "private"
    UNLISTED = "unlisted"
    PUBLIC = "public"


class YouTubePrivacy(StrEnum):
    PRIVATE = "private"
    UNLISTED = "unlisted"
    PUBLIC = "public"


class FacebookPrivacy(StrEnum):
    DRAFT = "draft"
    PUBLIC = "public"


class FacebookMode(StrEnum):
    REEL = "reel"
    VIDEO = "video"


class TikTokMode(StrEnum):
    DRAFT = "draft"
    DIRECT = "direct"


class JobStatus(StrEnum):
    DRAFT = "draft"
    QUEUED = "queued"
    VALIDATING = "validating"
    UPLOADING = "uploading"
    PROCESSING = "processing"
    PUBLISHED = "published"
    PAUSED_USER_ACTION = "paused_user_action"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"
    SKIPPED = "skipped"


class PauseReason(StrEnum):
    MISSED_SCHEDULE = "missed_schedule"
    REAUTH = "reauth"
    TIKTOK_FINISH_IN_APP = "tiktok_finish_in_app"
    TIKTOK_DIRECT_CONSENT = "tiktok_direct_consent"
    DUPLICATE_WARNING = "duplicate_warning"
    BROWSER_CHALLENGE = "browser_challenge"


class CommitState(StrEnum):
    NONE = "none"
    SENT = "sent"
    CONFIRMED = "confirmed"


class PostSource(StrEnum):
    UI = "ui"
    CLI = "cli"
    WATCH = "watch"
    INGEST = "ingest"


class AdapterKind(StrEnum):
    OFFICIAL = "official"
    PLAYWRIGHT = "playwright"


class AccountStatus(StrEnum):
    CONNECTED = "connected"
    TOKEN_EXPIRING = "token_expiring"
    REAUTH_REQUIRED = "reauth_required"
    DISABLED = "disabled"


class IssueLevel(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class Issue(StrictModel):
    level: IssueLevel
    code: str
    message: str


class ShortPrediction(StrictModel):
    """Best-effort prediction; YouTube alone decides Short classification."""

    likely_short: bool
    reason: str
    is_prediction: Literal[True] = True


class MediaInfo(StrictModel):
    path: str
    file_size: int = Field(gt=0)
    duration_seconds: float | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    rotation_degrees: int = 0
    fps: float | None = Field(default=None, gt=0)
    video_codec: str | None = None
    pixel_format: str | None = None
    audio_codec: str | None = None
    audio_channels: int | None = Field(default=None, ge=0)
    audio_sample_rate: int | None = Field(default=None, gt=0)
    container_format: str | None = None
    bit_rate: int | None = Field(default=None, ge=0)
    faststart_hint: bool | None = None
    short_prediction: ShortPrediction | None = None

    @property
    def aspect_ratio(self) -> float | None:
        if self.width is None or self.height is None or self.height == 0:
            return None
        return self.width / self.height


class YouTubeTargetOptions(StrictModel):
    account: str | None = None
    title: str | None = Field(default=None, max_length=100)
    description: str | None = None
    privacy: YouTubePrivacy | None = None
    tags: list[str] | None = None
    category_id: str = "22"
    made_for_kids: bool
    native_schedule: bool = False


class FacebookTargetOptions(StrictModel):
    account: str | None = None
    mode: FacebookMode = FacebookMode.REEL
    description: str | None = None
    privacy: FacebookPrivacy | None = None
    first_comment: str | None = None


class TikTokTargetOptions(StrictModel):
    account: str | None = None
    mode: TikTokMode = TikTokMode.DRAFT
    caption: str | None = None
    direct_privacy_level: str | None = None
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_content_toggle: bool = False
    brand_organic_toggle: bool = False
    direct_consent_accepted: bool = False


Hashtag = Annotated[str, Field(pattern=r"^[^\s#]+$")]


class TargetsIn(StrictModel):
    youtube: YouTubeTargetOptions | None = None
    facebook: FacebookTargetOptions | None = None
    tiktok: TikTokTargetOptions | None = None

    @model_validator(mode="after")
    def _at_least_one_target(self) -> TargetsIn:
        if self.youtube is None and self.facebook is None and self.tiktok is None:
            raise ValueError("targets must include at least one of: youtube, facebook, tiktok.")
        return self

    def configured_platforms(self) -> list[tuple[Platform, StrictModel]]:
        items: list[tuple[Platform, StrictModel]] = []
        if self.youtube is not None:
            items.append((Platform.YOUTUBE, self.youtube))
        if self.facebook is not None:
            items.append((Platform.FACEBOOK, self.facebook))
        if self.tiktok is not None:
            items.append((Platform.TIKTOK, self.tiktok))
        return items


class Sidecar(StrictModel):
    """Watch-folder and CLI sidecar v1 matching the documented JSON Schema."""

    schema_version: Literal[1]
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[Hashtag] = Field(default_factory=list)
    privacy: Privacy = Privacy.PRIVATE
    ai_generated: bool = False
    scheduled_at: datetime | None = None
    thumbnail: str | None = None
    targets: TargetsIn

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def _require_offset_string(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if "T" not in text and "t" not in text:
                raise ValueError(
                    "scheduled_at must be a full ISO 8601 date-time with UTC offset, "
                    "e.g. '2027-01-05T19:00:00+07:00'."
                )
            return text
        return value

    @field_validator("scheduled_at")
    @classmethod
    def _reject_naive_datetime(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "scheduled_at must include a timezone offset (e.g. +07:00 or Z). "
                "Naive datetimes are rejected so posts never fire at the wrong hour."
            )
        return value

    @field_validator("thumbnail")
    @classmethod
    def _validate_thumbnail_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value == "" or value.strip() != value:
            raise ValueError("thumbnail must be a non-empty file name without padding spaces.")
        if "/" in value or "\\" in value or ":" in value or "\x00" in value:
            raise ValueError("thumbnail must be a file name in the same folder (no path).")
        if value in {".", ".."}:
            raise ValueError("thumbnail cannot be '.' or '..'.")
        return value


class UploadPlan(StrictModel):
    """Exact redacted plan printed during dry run."""

    platform: Platform
    adapter: AdapterKind = AdapterKind.OFFICIAL
    account_label: str
    requested_privacy: str
    effective_privacy: str
    safe_mode: bool
    endpoints: list[str]
    request_body: dict[str, Any]
    chunk_plan: dict[str, Any] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)


class UploadJob(StrictModel):
    """Adapter-facing job snapshot (contains no database handle)."""

    target_id: str
    post_id: str
    platform: Platform
    account_id: int
    account_external_id: str
    account_display_name: str
    video_path: Path
    video_size: int
    thumbnail_path: Path | None = None
    title: str
    description: str
    hashtags: list[str] = Field(default_factory=list)
    requested_privacy: Privacy
    target_privacy: str | None = None
    effective_privacy: str
    ai_generated: bool
    safe_mode: bool
    scheduled_at: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = False
    chunk_size_mb: int = 4
    commit_state: CommitState = CommitState.NONE
    session_ref: str | None = None
    session_uri: str | None = None
    session_expires_at: str | None = None
    bytes_sent: int = 0


class AccountRecord(StrictModel):
    id: int
    platform: Platform
    external_id: str
    display_name: str
    is_default: bool
    status: AccountStatus
    created_at: str


class PostRecord(StrictModel):
    id: str
    idempotency_key: str
    source: PostSource
    video_path: str
    video_sha256: str
    video_size: int
    thumbnail_path: str | None
    title: str
    description: str
    hashtags: list[str]
    privacy: Privacy
    ai_generated: bool
    probe: MediaInfo | None
    scheduled_at: str | None
    created_at: str
    updated_at: str


class TargetRecord(StrictModel):
    id: str
    post_id: str
    account_id: int
    platform: Platform
    adapter: AdapterKind
    options: dict[str, Any]
    dry_run: bool
    effective_privacy: str | None
    status: JobStatus
    pause_reason: str | None
    commit_state: CommitState
    session_ref: str | None
    session_expires_at: str | None
    bytes_sent: int
    platform_post_id: str | None
    platform_url: str | None
    published_at: str | None
    retry_count: int
    next_retry_at: str | None
    last_error_code: str | None
    last_error: str | None
    lease_owner: str | None
    lease_expires_at: str | None
    created_at: str
    updated_at: str


class EventRecord(StrictModel):
    id: int
    target_id: str
    at: str
    from_status: str | None
    to_status: str | None
    message: str
    data: dict[str, Any] | None = None


class PostDetail(StrictModel):
    post: PostRecord
    targets: list[TargetRecord]
    events_by_target: dict[str, list[EventRecord]]
    deduplicated: bool = False
    duplicate_video_warning: bool = False


class AddResult(StrictModel):
    dry_run: bool
    post_detail: PostDetail | None = None
    plans: list[UploadPlan] = Field(default_factory=list)
    issues_by_platform: dict[Platform, list[Issue]] = Field(default_factory=dict)
    deduplicated: bool = False
    duplicate_video_warning: bool = False
