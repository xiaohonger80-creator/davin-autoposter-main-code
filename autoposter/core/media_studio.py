"""FFmpeg 8.x media helpers: frame picker, smart compress, watermark overlay, outro bumper."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from autoposter.core.studio_utils import validate_preflight_summary
from autoposter.paths import find_binary

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_CORNER_OVERLAY = {
    "top_left": "24:24",
    "top_right": "W-w-24:24",
    "bottom_left": "24:H-h-24",
    "bottom_right": "W-w-24:H-h-24",
}


async def _run_proc(cmd: list[str], *, timeout: float = 600.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"FFmpeg/ffprobe timed out after {timeout:.0f}s.") from None
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace"),
        err.decode("utf-8", errors="replace"),
    )


async def probe_preflight(
    video_path: Path, *, ffprobe_override: str | None = None
) -> dict[str, Any]:
    """Probe local video dimensions, duration, audio, codec, and Reel/Short preflight badges."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")
    exe = find_binary("ffprobe", ffprobe_override)
    if exe is None:
        raise RuntimeError("ffprobe not found.")
    rc, out, err = await _run_proc(
        [
            str(exe),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ],
        timeout=30.0,
    )
    if rc != 0:
        raise RuntimeError(f"ffprobe failed: {err[:300]}")
    data = json.loads(out)
    streams = data.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    width = int(v_stream["width"]) if v_stream and v_stream.get("width") else None
    height = int(v_stream["height"]) if v_stream and v_stream.get("height") else None
    codec = str(v_stream.get("codec_name") or "") if v_stream else ""
    fmt = data.get("format") or {}
    dur_raw = fmt.get("duration") or (v_stream.get("duration") if v_stream else None)
    duration = float(dur_raw) if dur_raw is not None else None
    size_bytes = video_path.stat().st_size
    summary = validate_preflight_summary(
        width=width,
        height=height,
        duration_sec=duration,
        has_audio=a_stream is not None,
        size_bytes=size_bytes,
    )
    summary.update(
        {
            "width": width,
            "height": height,
            "duration_sec": round(duration, 2) if duration is not None else None,
            "has_audio": a_stream is not None,
            "codec": codec,
            "video_path": str(video_path),
        }
    )
    return summary


async def extract_video_frame(
    video_path: Path,
    out_jpg: Path,
    *,
    timestamp_sec: float = 1.0,
    ffmpeg_override: str | None = None,
) -> Path:
    """Grab one crisp JPEG thumbnail frame from a local video at `timestamp_sec`."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")
    exe = find_binary("ffmpeg", ffmpeg_override)
    if exe is None:
        raise RuntimeError("ffmpeg not found.")
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    ts = max(0.0, timestamp_sec)
    rc, _, err = await _run_proc(
        [
            str(exe),
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(out_jpg),
        ],
        timeout=30.0,
    )
    if rc != 0 or not out_jpg.is_file():
        raise RuntimeError(f"Frame extraction failed: {err[:300]}")
    return out_jpg


async def optimize_video_for_upload(
    video_path: Path,
    out_path: Path,
    *,
    max_height: int = 1080,
    crf: int = 23,
    watermark_path: Path | None = None,
    watermark_corner: str = "bottom_right",
    outro_path: Path | None = None,
    ffmpeg_override: str | None = None,
) -> dict[str, Any]:
    """Compress to H.264 + AAC +faststart, optionally stamping watermark & appending outro clip."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")
    exe = find_binary("ffmpeg", ffmpeg_override)
    if exe is None:
        raise RuntimeError("ffmpeg not found.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    safe_crf = max(18, min(32, int(crf)))
    safe_h = max(480, min(2160, int(max_height)))

    cmd: list[str] = [str(exe), "-y", "-i", str(video_path)]
    use_wm = watermark_path is not None and watermark_path.is_file()
    use_outro = outro_path is not None and outro_path.is_file()

    if use_wm:
        assert watermark_path is not None
        cmd.extend(["-i", str(watermark_path)])
    if use_outro:
        assert outro_path is not None
        cmd.extend(["-i", str(outro_path)])

    scale_expr = f"scale=-2:'min({safe_h},ih)':force_divisible_by=2"
    if use_wm and not use_outro:
        pos = _CORNER_OVERLAY.get(watermark_corner, _CORNER_OVERLAY["bottom_right"])
        fc = f"[0:v]{scale_expr}[base];[1:v]scale=140:-1[wm];[base][wm]overlay={pos}[vout]"
        cmd.extend(["-filter_complex", fc, "-map", "[vout]", "-map", "0:a?"])
    elif not use_wm and not use_outro:
        cmd.extend(["-vf", scale_expr])
    else:
        # Full filter graph when appending an outro clip (with or without watermark).
        outro_idx = 2 if use_wm else 1
        if use_wm:
            pos = _CORNER_OVERLAY.get(watermark_corner, _CORNER_OVERLAY["bottom_right"])
            v_part = (
                f"[0:v]{scale_expr},setsar=1[b];[1:v]scale=140:-1[wm];"
                f"[b][wm]overlay={pos}[v0];"
            )
        else:
            v_part = f"[0:v]{scale_expr},setsar=1[v0];"
        fc = (
            f"{v_part}"
            f"[{outro_idx}:v]{scale_expr},setsar=1[v1];"
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo[a0];"
            f"[{outro_idx}:a]aresample=48000,aformat=channel_layouts=stereo[a1];"
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vout][aout]"
        )
        cmd.extend(["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            str(safe_crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    )
    rc, _, err = await _run_proc(cmd, timeout=900.0)
    if rc != 0 or not out_path.is_file():
        raise RuntimeError(f"Video optimization failed: {err[-400:]}")

    orig_mb = round(video_path.stat().st_size / (1024 * 1024), 1)
    new_mb = round(out_path.stat().st_size / (1024 * 1024), 1)
    saved_pct = round((1 - (new_mb / orig_mb)) * 100, 1) if orig_mb > 0 else 0.0
    return {
        "output_path": str(out_path),
        "original_mb": orig_mb,
        "optimized_mb": new_mb,
        "saved_pct": saved_pct,
        "watermark_applied": use_wm,
        "outro_applied": use_outro,
    }
