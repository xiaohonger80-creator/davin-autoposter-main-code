"""Chunk planners and bounded-memory async file-range streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

MIB = 1024 * 1024


def plan_youtube(size: int, want_mib: int) -> list[tuple[int, int]]:
    """Half-open (start, end) ranges. Every chunk but the last is a multiple of 256 KiB."""
    if size <= 0:
        raise ValueError(f"Video size must be positive (got {size}).")
    step = max(1, want_mib) * MIB  # any whole MiB is a multiple of 256 KiB
    return [(s, min(s + step, size)) for s in range(0, size, step)]


def plan_tiktok(size: int, want_mib: int) -> tuple[int, int, list[tuple[int, int]]]:
    """Return (chunk_size, total_chunk_count, ranges). The last chunk absorbs the remainder."""
    if size <= 0:
        raise ValueError(f"Video size must be positive (got {size}).")
    step = min(max(want_mib, 6), 64) * 1_000_000  # 6..64 MB is safe under MB or MiB
    if size <= step:  # small file: one whole chunk
        return size, 1, [(0, size)]
    count = size // step  # floor, NOT ceil
    ranges = [(i * step, (i + 1) * step) for i in range(count)]
    ranges[-1] = (ranges[-1][0], size)
    return step, count, ranges


def _open_and_seek(path: Path, start: int) -> object:
    fh = path.open("rb")
    try:
        fh.seek(start)
        return fh
    except BaseException:
        fh.close()
        raise


def _read_some(fh: object, size: int) -> bytes:
    return fh.read(size)  # type: ignore[attr-defined, no-any-return]


def _close_file(fh: object) -> None:
    fh.close()  # type: ignore[attr-defined]


async def iter_file_range(
    path: Path,
    start: int,
    end: int,
    *,
    buffer_size: int = MIB,
) -> AsyncIterator[bytes]:
    """Yield bytes in [start, end) using fixed-size disk reads via asyncio.to_thread.

    Memory usage stays bounded by buffer_size regardless of file or chunk size.
    """
    if start < 0 or end < start:
        raise ValueError(f"Invalid byte range [{start}, {end}).")
    if buffer_size <= 0:
        raise ValueError(f"buffer_size must be positive (got {buffer_size}).")
    remaining = end - start
    if remaining == 0:
        return

    fh = await asyncio.to_thread(_open_and_seek, path, start)
    try:
        while remaining > 0:
            to_read = min(buffer_size, remaining)
            chunk = await asyncio.to_thread(_read_some, fh, to_read)
            if not chunk:
                raise EOFError(
                    f"Unexpected EOF reading {path} at offset {end - remaining} "
                    f"(expected {end} bytes)."
                )
            remaining -= len(chunk)
            yield chunk
    finally:
        await asyncio.to_thread(_close_file, fh)
