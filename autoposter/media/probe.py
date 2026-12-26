"""Async ffprobe wrapper with rotation-aware dimensions and faststart hint."""

from __future__ import annotations

import asyncio
import json
import struct
from pathlib import Path
from typing import Any

from autoposter.core.models import MediaInfo, ShortPrediction
from autoposter.paths import find_binary

# Prediction heuristic only; YouTube alone classifies Shorts server-side.
# Checked 2026-12-26 against YouTube Shorts docs (vertical/square, up to 3 min).
YT_SHORT_MAX_SECONDS_PREDICTION = 180.0


class ProbeError(RuntimeError):
    """Raised when ffprobe is missing or fails to read a media file."""


def _parse_fps(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    if "/" in value:
        num_s, den_s = value.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
        except ValueError:
            return None
        if den <= 0 or num <= 0:
            return None
        return round(num / den, 3)
    try:
        parsed = float(value)
    except ValueError:
        return None
    return round(parsed, 3) if parsed > 0 else None


def _extract_rotation(video_stream: dict[str, Any]) -> int:
    side_data = video_stream.get("side_data_list")
    if isinstance(side_data, list):
        for entry in side_data:
            if isinstance(entry, dict) and "rotation" in entry:
                try:
                    return round(float(entry["rotation"])) % 360
                except (TypeError, ValueError):
                    pass
    tags = video_stream.get("tags")
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return round(float(tags["rotate"])) % 360
        except (TypeError, ValueError):
            pass
    return 0


def detect_faststart_hint(path: Path, max_boxes: int = 64) -> bool | None:
    """Return True if moov precedes mdat in an MP4/MOV container, False if after, else None."""
    try:
        size = path.stat().st_size
        offset = 0
        moov_pos: int | None = None
        mdat_pos: int | None = None
        with path.open("rb") as fh:
            for _ in range(max_boxes):
                if offset + 8 > size:
                    break
                fh.seek(offset)
                header = fh.read(8)
                if len(header) < 8:
                    break
                box_size, box_type_bytes = struct.unpack(">I4s", header)
                box_type = box_type_bytes.decode("latin-1", errors="ignore")
                if box_size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    box_size = struct.unpack(">Q", ext)[0]
                elif box_size == 0:
                    box_size = size - offset
                if box_size < 8:
                    return None
                if box_type == "moov" and moov_pos is None:
                    moov_pos = offset
                elif box_type == "mdat" and mdat_pos is None:
                    mdat_pos = offset
                if moov_pos is not None and mdat_pos is not None:
                    return moov_pos < mdat_pos
                offset += box_size
    except OSError:
        return None
    if moov_pos is not None and mdat_pos is None:
        return True
    if mdat_pos is not None and moov_pos is None:
        return False
    return None


def predict_youtube_short(
    width: int | None,
    height: int | None,
    duration_seconds: float | None,
) -> ShortPrediction | None:
    """Predict whether YouTube will classify a video as a Short (not guaranteed)."""
    if width is None or height is None or duration_seconds is None:
        return None
    if duration_seconds <= 0:
        return ShortPrediction(likely_short=False, reason="Duration is zero.")
    is_vertical_or_square = height >= width
    within_length = duration_seconds <= YT_SHORT_MAX_SECONDS_PREDICTION
    if is_vertical_or_square and within_length:
        return ShortPrediction(
            likely_short=True,
            reason=(
                f"Prediction only: {width}x{height} (vertical/square) and "
                f"{duration_seconds:.1f}s <= {YT_SHORT_MAX_SECONDS_PREDICTION:.0f}s."
            ),
        )
    reasons: list[str] = []
    if not is_vertical_or_square:
        reasons.append(f"landscape aspect ({width}x{height})")
    if not within_length:
        reasons.append(
            f"duration {duration_seconds:.1f}s > {YT_SHORT_MAX_SECONDS_PREDICTION:.0f}s"
        )
    return ShortPrediction(
        likely_short=False,
        reason=f"Prediction only: {', '.join(reasons)}.",
    )


def parse_ffprobe_json(path: Path, file_size: int, payload: dict[str, Any]) -> MediaInfo:
    """Parse raw ffprobe JSON into a rotation-aware MediaInfo model."""
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}

    video_stream: dict[str, Any] | None = None
    audio_stream: dict[str, Any] | None = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        codec_type = stream.get("codec_type")
        if codec_type == "video" and video_stream is None:
            video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    width: int | None = None
    height: int | None = None
    rotation = 0
    fps: float | None = None
    video_codec: str | None = None
    pixel_format: str | None = None

    if video_stream is not None:
        raw_w = video_stream.get("width")
        raw_h = video_stream.get("height")
        width = int(raw_w) if isinstance(raw_w, int) and raw_w > 0 else None
        height = int(raw_h) if isinstance(raw_h, int) and raw_h > 0 else None
        rotation = _extract_rotation(video_stream)
        if rotation in {90, 270} and width is not None and height is not None:
            width, height = height, width
        fps = _parse_fps(video_stream.get("avg_frame_rate")) or _parse_fps(
            video_stream.get("r_frame_rate")
        )
        vc = video_stream.get("codec_name")
        video_codec = str(vc) if vc else None
        pf = video_stream.get("pix_fmt")
        pixel_format = str(pf) if pf else None

    audio_codec: str | None = None
    audio_channels: int | None = None
    audio_sample_rate: int | None = None
    if audio_stream is not None:
        ac = audio_stream.get("codec_name")
        audio_codec = str(ac) if ac else None
        ch = audio_stream.get("channels")
        audio_channels = int(ch) if isinstance(ch, int) and ch >= 0 else None
        sr = audio_stream.get("sample_rate")
        if sr is not None:
            try:
                parsed_sr = int(sr)
                if parsed_sr > 0:
                    audio_sample_rate = parsed_sr
            except (TypeError, ValueError):
                pass

    duration_seconds: float | None = None
    raw_dur = fmt.get("duration")
    if raw_dur is None and video_stream is not None:
        raw_dur = video_stream.get("duration")
    if raw_dur is not None:
        try:
            parsed_dur = float(raw_dur)
            if parsed_dur >= 0:
                duration_seconds = round(parsed_dur, 3)
        except (TypeError, ValueError):
            pass

    bit_rate: int | None = None
    raw_br = fmt.get("bit_rate")
    if raw_br is not None:
        try:
            parsed_br = int(raw_br)
            if parsed_br >= 0:
                bit_rate = parsed_br
        except (TypeError, ValueError):
            pass

    fmt_name = fmt.get("format_name")
    container = str(fmt_name) if fmt_name else None
    faststart_hint = (
        detect_faststart_hint(path) if path.suffix.lower() in {".mp4", ".mov"} else None
    )

    return MediaInfo(
        path=str(path),
        file_size=file_size,
        duration_seconds=duration_seconds,
        width=width,
        height=height,
        rotation_degrees=rotation,
        fps=fps,
        video_codec=video_codec,
        pixel_format=pixel_format,
        audio_codec=audio_codec,
        audio_channels=audio_channels,
        audio_sample_rate=audio_sample_rate,
        container_format=container,
        bit_rate=bit_rate,
        faststart_hint=faststart_hint,
        short_prediction=predict_youtube_short(width, height, duration_seconds),
    )


async def probe_media(path: Path, *, ffprobe_path: str | None = None) -> MediaInfo:
    """Inspect a video file using ffprobe without shell=True."""
    if not path.is_file():
        raise ProbeError(f"Video file not found: {path}")
    file_size = path.stat().st_size
    if file_size <= 0:
        raise ProbeError(f"Video file is empty (0 bytes): {path}")

    binary = find_binary("ffprobe", ffprobe_path)
    if binary is None:
        raise ProbeError(
            "ffprobe was not found on PATH or in ./bin. Install ffmpeg/ffprobe "
            "or set FFPROBE_PATH in .env."
        )

    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_bytes, stderr_bytes = await proc.communicate()
    if proc.returncode != 0:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise ProbeError(
            f"ffprobe failed for '{path.name}' (exit {proc.returncode}): "
            f"{stderr_text or 'no error details'}"
        )

    try:
        payload = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe returned invalid JSON for '{path.name}': {exc}") from exc

    if not isinstance(payload, dict):
        raise ProbeError(f"ffprobe output for '{path.name}' was not a JSON object.")

    return parse_ffprobe_json(path, file_size, payload)
