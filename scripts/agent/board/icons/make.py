#!/usr/bin/env python3
"""Draw the icons beside this file: two rails, one with a lit lamp. Run by hand after a change; only its output is installed."""

import struct
import zlib
from pathlib import Path

GROUND, RAIL, LAMP = (16, 42, 34), (74, 112, 98), (110, 226, 172)
# Left, top, right, bottom of round-ended bars on a square of 1; the last is the lamp.
BARS = [(0.22, 0.35, 0.78, 0.41, RAIL), (0.22, 0.59, 0.78, 0.65, RAIL), (0.22, 0.35, 0.60, 0.41, LAMP),
        (0.50, 0.27, 0.72, 0.49, LAMP), (0.28, 0.53, 0.46, 0.71, RAIL)]
SAMPLES = 4


def colour(x: float, y: float) -> tuple[int, int, int]:
    found = GROUND
    for left, top, right, bottom, paint in BARS:
        radius = (bottom - top) / 2
        nearest = min(max(x, left + radius), right - radius)
        if (x - nearest) ** 2 + (y - top - radius) ** 2 <= radius ** 2:
            found = paint
    return found


def png(size: int) -> bytes:
    rows = bytearray()
    for row in range(size):
        rows.append(0)
        for column in range(size):
            points = [colour((column + (i + 0.5) / SAMPLES) / size, (row + (j + 0.5) / SAMPLES) / size)
                      for i in range(SAMPLES) for j in range(SAMPLES)]
            rows += bytes(round(sum(point[part] for point in points) / len(points)) for part in range(3))
    chunks = [(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)), (b"IDAT", zlib.compress(bytes(rows), 9)), (b"IEND", b"")]
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(content)) + name + content + struct.pack(">I", zlib.crc32(name + content)) for name, content in chunks)


if __name__ == "__main__":
    for width in (180, 192, 512):
        (Path(__file__).parent / f"icon-{width}.png").write_bytes(png(width))
