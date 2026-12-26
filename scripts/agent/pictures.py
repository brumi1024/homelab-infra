"""Put the pictures of a build where a phone on the tailnet can see them. See docs/builder.md.

They were made by code nobody has read, so only their pixels are kept: each is unpacked, checked and written anew.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import time
import zlib
from pathlib import Path

SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
MAX_SIDE = 16384
MAX_PIXELS = 64 * 1024 * 1024
MAX_FILES = 12
KEEP_DAYS = 30
FOLDER = re.compile(r"([0-9]{8})T[0-9]{6}Z-[0-9a-f]{6}")


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def redraw(raw: bytes) -> bytes | None:
    """The same picture with nothing but its pixels and colours, or nothing when it is no plain PNG."""
    if not raw.startswith(SIGNATURE):
        return None
    parts: dict[bytes, bytes] = {}
    at = len(SIGNATURE)
    while at + 12 <= len(raw) and b"IEND" not in parts:
        length, kind = struct.unpack(">I4s", raw[at:at + 8])
        if at + 12 + length > len(raw):
            return None
        parts[kind] = parts.get(kind, b"") + raw[at + 8:at + 8 + length]
        at += 12 + length
    head = parts.get(b"IHDR", b"")
    if len(head) != 13 or b"IEND" not in parts:
        return None
    width, height, depth, colour, packing, filtering, interlaced = struct.unpack(">IIBBBBB", head)
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE) or depth not in DEPTHS.get(colour, ()) or packing or filtering or interlaced:
        return None
    line = 1 + (width * depth * CHANNELS[colour] + 7) // 8
    if line * height > MAX_PIXELS:
        return None
    unpacker = zlib.decompressobj()
    try:
        pixels = unpacker.decompress(parts.get(b"IDAT", b""), line * height + 1)
    except zlib.error:
        return None
    if len(pixels) != line * height or max(pixels[::line]) > 4:
        return None
    palette, clear = parts.get(b"PLTE", b""), parts.get(b"tRNS", b"")
    if colour == 3 and (not palette or len(palette) % 3 or len(palette) > 768) or len(clear) > 256:
        return None
    return b"".join((SIGNATURE, chunk(b"IHDR", head), chunk(b"PLTE", palette) if colour == 3 else b"",
                     chunk(b"tRNS", clear) if clear and colour in (0, 2, 3) else b"", chunk(b"IDAT", zlib.compress(pixels, 6)), chunk(b"IEND", b"")))


def show(found: list[tuple[str, bytes | None, bytes]], job_dir: Path, folder: Path, address: str) -> list[dict]:
    """Save the pictures of a job under names of our own, and tell the board where they are."""
    clear_old(folder)
    place = folder / job_dir.name
    shown = []
    for number, (name, before, after) in enumerate(found, 1):
        links = {}
        for side, picture in (("before", before), ("after", after)):
            links[side] = ""
            if picture:
                place.mkdir(parents=True, exist_ok=True, mode=0o755)
                (place / f"{number}-{side}.png").write_bytes(picture)
                links[side] = f"{address}/{place.name}/{number}-{side}.png"
        shown.append({"name": name, **links})
    if shown:
        # Without it the web server would list the folder.
        for index in (folder / "index.html", place / "index.html"):
            index.touch()
        (job_dir / "pictures.json").write_text(json.dumps(shown, ensure_ascii=False) + "\n")
    return shown


def clear_old(folder: Path) -> None:
    oldest = time.strftime("%Y%m%d", time.gmtime(time.time() - KEEP_DAYS * 86400))
    for old in folder.iterdir() if folder.is_dir() else ():
        if (match := FOLDER.fullmatch(old.name)) and match[1] < oldest:
            shutil.rmtree(old, ignore_errors=True)
