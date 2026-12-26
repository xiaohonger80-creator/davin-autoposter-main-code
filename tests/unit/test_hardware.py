"""Hardware profile classification matrix and precedence tests."""

from __future__ import annotations

import pytest

from autoposter.config import FfmpegMode, ProfileChoice, Settings
from autoposter.hardware import HardwareInfo, classify, resolve_profile


@pytest.mark.parametrize(
    ("ram_gib", "cores", "expected"),
    [
        # 4 GB
        (4.0, 2, "low"),
        (4.0, 4, "low"),
        (4.0, 6, "low"),
        (4.0, 8, "low"),
        (4.0, 16, "low"),
        # 7.7 GB (typical firmware-reserved 8 GB machine)
        (7.7, 2, "low"),
        (7.7, 4, "low"),
        (7.7, 6, "low"),
        (7.7, 8, "low"),
        (7.7, 16, "low"),
        # 12 GB
        (12.0, 2, "low"),
        (12.0, 4, "low"),
        (12.0, 6, "balanced"),
        (12.0, 8, "balanced"),
        (12.0, 16, "balanced"),
        # 15.7 GB (typical firmware-reserved 16 GB machine)
        (15.7, 2, "low"),
        (15.7, 4, "low"),
        (15.7, 6, "balanced"),
        (15.7, 8, "high"),
        (15.7, 16, "high"),
        # 64 GB
        (64.0, 2, "low"),
        (64.0, 4, "low"),
        (64.0, 6, "balanced"),
        (64.0, 8, "high"),
        (64.0, 16, "high"),
    ],
)
def test_classify_matrix(ram_gib: float, cores: int, expected: str) -> None:
    assert classify(ram_gib, cores) == expected


def test_profile_precedence_env_over_profile_over_autodetect() -> None:
    hw_low = HardwareInfo(ram_gib=4.0, physical_cores=2, logical_cores=4)
    auto = resolve_profile(Settings(_env_file=None), hw=hw_low)
    assert auto.name == "low"
    assert auto.max_concurrent_uploads == 1
    assert auto.chunk_size_mb == 4
    assert auto.ffmpeg_mode == FfmpegMode.PROBE_ONLY
    assert auto.transcode_threads == 2
    assert auto.below_normal_priority is True

    forced = resolve_profile(
        Settings(_env_file=None, profile=ProfileChoice.HIGH),
        hw=hw_low,
    )
    assert forced.name == "high"
    assert forced.max_concurrent_uploads == 3
    assert forced.chunk_size_mb == 32
    assert forced.ffmpeg_mode == FfmpegMode.AUTO_HWACCEL

    overridden = resolve_profile(
        Settings(
            _env_file=None,
            profile=ProfileChoice.HIGH,
            max_concurrent_uploads=2,
            chunk_size_mb=12,
            ffmpeg_mode=FfmpegMode.REMUX,
        ),
        hw=hw_low,
    )
    assert overridden.name == "high"
    assert overridden.max_concurrent_uploads == 2
    assert overridden.chunk_size_mb == 12
    assert overridden.ffmpeg_mode == FfmpegMode.REMUX
