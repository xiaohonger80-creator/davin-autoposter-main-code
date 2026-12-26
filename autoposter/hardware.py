"""Hardware detection and performance profile selection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import psutil

from autoposter.config import FfmpegMode, ProfileChoice, Settings

ProfileName = Literal["low", "balanced", "high"]
MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class HardwareInfo:
    ram_gib: float
    physical_cores: int | None
    logical_cores: int

    @property
    def cores_for_classification(self) -> int:
        return self.physical_cores or self.logical_cores or 1


@dataclass(frozen=True, slots=True)
class Profile:
    name: ProfileName
    max_concurrent_uploads: int
    chunk_size_mb: int
    ffmpeg_mode: FfmpegMode
    transcode_threads: int
    below_normal_priority: bool
    browser_concurrency: int = 1
    read_buffer_bytes: int = MIB


def classify(ram_gib: float, cores: int) -> ProfileName:
    """Classify machine into low / balanced / high.

    Firmware/iGPU reserve RAM: an "8 GB" PC reports ~7.7 GiB, a "16 GB" PC ~15.7 GiB.
    """
    if ram_gib <= 8.5 or cores <= 4:
        return "low"
    if ram_gib >= 15.0 and cores >= 8:
        return "high"
    return "balanced"


def detect_hardware() -> HardwareInfo:
    """Inspect current machine RAM and CPU counts via psutil."""
    total_bytes = int(psutil.virtual_memory().total)
    ram_gib = total_bytes / (1024**3)
    physical = psutil.cpu_count(logical=False)
    logical = psutil.cpu_count(logical=True) or 1
    return HardwareInfo(ram_gib=ram_gib, physical_cores=physical, logical_cores=logical)


def _base_profile(name: ProfileName, cores: int) -> Profile:
    if name == "low":
        return Profile(
            name="low",
            max_concurrent_uploads=1,
            chunk_size_mb=4,
            ffmpeg_mode=FfmpegMode.PROBE_ONLY,
            transcode_threads=2,
            below_normal_priority=True,
        )
    if name == "high":
        return Profile(
            name="high",
            max_concurrent_uploads=3,
            chunk_size_mb=32,
            ffmpeg_mode=FfmpegMode.AUTO_HWACCEL,
            transcode_threads=max(1, cores),
            below_normal_priority=False,
        )
    return Profile(
        name="balanced",
        max_concurrent_uploads=2,
        chunk_size_mb=8,
        ffmpeg_mode=FfmpegMode.REMUX,
        transcode_threads=max(1, cores // 2),
        below_normal_priority=False,
    )


def resolve_profile(settings: Settings, hw: HardwareInfo | None = None) -> Profile:
    """Resolve effective profile: explicit .env override -> PROFILE -> auto-detect."""
    info = detect_hardware() if hw is None else hw
    cores = info.cores_for_classification

    if settings.profile == ProfileChoice.AUTO:
        selected: ProfileName = classify(info.ram_gib, cores)
    else:
        selected = settings.profile.value  # type: ignore[assignment]

    base = _base_profile(selected, cores)
    return Profile(
        name=base.name,
        max_concurrent_uploads=(
            settings.max_concurrent_uploads
            if settings.max_concurrent_uploads is not None
            else base.max_concurrent_uploads
        ),
        chunk_size_mb=(
            settings.chunk_size_mb if settings.chunk_size_mb is not None else base.chunk_size_mb
        ),
        ffmpeg_mode=(
            settings.ffmpeg_mode if settings.ffmpeg_mode is not None else base.ffmpeg_mode
        ),
        transcode_threads=base.transcode_threads,
        below_normal_priority=base.below_normal_priority,
        browser_concurrency=base.browser_concurrency,
        read_buffer_bytes=base.read_buffer_bytes,
    )
