"""Global pytest fixtures, including blocking all non-loopback network sockets."""

from __future__ import annotations

import ipaddress
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

from autoposter.config import Settings

_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_SOCKET_CONNECT = socket.socket.connect


def _is_loopback_target(address: Any) -> bool:
    if isinstance(address, tuple) and len(address) >= 1:
        host = address[0]
        if isinstance(host, bytes):
            host = host.decode("ascii", errors="ignore")
        if not isinstance(host, str):
            return False
        if host in {"localhost", "127.0.0.1", "::1"}:
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False
    return True  # AF_UNIX or non-IP sockets


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee automated tests never touch external networks."""

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _is_loopback_target(address):
            raise RuntimeError(f"Blocked outbound network connection to {address!r} during test.")
        return _REAL_SOCKET_CONNECT(self, address)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> socket.socket:
        if not _is_loopback_target(address):
            raise RuntimeError(f"Blocked outbound create_connection to {address!r} during test.")
        return _REAL_CREATE_CONNECTION(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


@pytest.fixture
def make_settings(tmp_path: Path) -> Any:
    """Build isolated Settings pointing at tmp_path without reading repo .env."""

    def _build(**overrides: Any) -> Settings:
        defaults: dict[str, Any] = {
            "data_dir": tmp_path / "data",
            "inbox_dir": tmp_path / "inbox",
            "safe_mode_lock": True,
            "dry_run": False,
        }
        defaults.update(overrides)
        return Settings(_env_file=None, **defaults)

    return _build


@pytest.fixture
def sample_khmer_media(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real tiny 9:16 MP4 and thumbnail in a Khmer-named folder via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed on PATH")

    folder = tmp_path / "រឿង និទាន ខ្មែរ"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / "រឿង ភាគ ១ 🌾.mp4"
    thumb = folder / "រឿង ភាគ ១.jpg"

    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=360x640:d=1:r=24",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(video),
        ],
        check=True,
    )
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=gold:s=360x640:d=1",
            "-frames:v",
            "1",
            str(thumb),
        ],
        check=True,
    )
    return video, thumb
