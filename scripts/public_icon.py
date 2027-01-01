"""Draw the public source icon from geometry. Run with Python 3 to emit PNG on stdout."""
import math
import struct
import sys
import zlib

SIZE = 1024


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def render() -> bytes:
    navy, paper, mint = bytes.fromhex("102449"), bytes.fromhex("fff9ed"), bytes.fromhex("61efd3")
    rows = [bytearray(navy * SIZE) for _ in range(SIZE)]

    def rounded(left, top, width, height, radius, color):
        for y in range(height):
            dy = max(radius - 1 - y, y - (height - radius), 0)
            inset = radius - math.isqrt(radius * radius - dy * dy)
            rows[top + y][3 * (left + inset):3 * (left + width - inset)] = color * (width - 2 * inset)

    # Ring-bound notebook, with the recording trace above a short rule.
    rounded(160, 192, 704, 704, 96, paper)
    for x in (288, 640):
        rounded(x - 16, 192, 128, 144, 64, navy)
        rounded(x, 96, 96, 208, 48, mint)
    for i, height in enumerate((128, 256, 352, 192, 96)):
        rounded(248 + 112 * i, 544 - height // 2, 80, height, 40, bytes.fromhex("006862"))
    rounded(272, 768, 336, 64, 32, navy)
    raw = b"".join(b"\0" + row for row in rows)
    header = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    sys.stdout.buffer.write(render())
