"""Generates the app icons (a lime progress ring on a dark tile) without any image libraries."""
import math
import struct
import zlib
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
BG = (14, 17, 15)
TRACK = (38, 44, 39)
ACCENT = (182, 243, 106)


def pixel(x: float, y: float) -> tuple:
    dx, dy = x - 0.5, y - 0.5
    r = math.hypot(dx, dy)
    if 0.24 <= r <= 0.34:
        angle = (math.degrees(math.atan2(dx, -dy)) + 360) % 360  # 0 at top, clockwise
        if angle <= 270:
            return ACCENT
        return TRACK
    return BG


def render(size: int, ss: int = 3) -> bytes:
    rows = []
    for py in range(size):
        row = bytearray([0])
        for px in range(size):
            acc = [0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    c = pixel((px + (sx + 0.5) / ss) / size, (py + (sy + 0.5) / ss) / size)
                    for i in range(3):
                        acc[i] += c[i]
            row += bytes(round(v / ss / ss) for v in acc)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    for name, size in (("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
        (WEB / name).write_bytes(render(size))
        print("wrote", name)
