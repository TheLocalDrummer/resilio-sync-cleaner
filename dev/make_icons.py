#!/usr/bin/env python3
"""Rebuild the icon files in assets/ from assets/logo.svg. macOS only (uses qlmanage, sips and iconutil).

    python3 dev/make_icons.py

Quick Look renders the drawing on a white background, so this script cuts the corners back out: everything outside
the rounded square becomes transparent, with a smooth edge.
"""
import os
import struct
import subprocess
import sys
import tempfile
import zlib

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ASSETS = os.path.join(ROOT, "assets")
SCALE = 0.86                      # the drawing's own scale inside its 1024 canvas (see the <g> in logo.svg)
BACKGROUND = (0x23, 0x26, 0x2d)   # the rounded square's colour


def read_png(path):
    data = open(path, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    i, idat, head = 8, b"", None
    while i < len(data):
        n, kind = struct.unpack(">I4s", data[i:i + 8])
        body = data[i + 8:i + 8 + n]
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        i += 12 + n
    w, h, depth, colour, _c, _f, interlace = head
    assert (depth, colour, interlace) == (8, 6, 0), "expected 8-bit RGBA, not interlaced"
    raw, stride, rows, prev = zlib.decompress(idat), w * 4, [], bytearray(w * 4)
    for y in range(h):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for x in range(stride):
            a = line[x - 4] if x >= 4 else 0
            b = prev[x]
            c = prev[x - 4] if x >= 4 else 0
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    return w, h, rows


def write_png(path, w, h, rows):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    open(path, "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def cut_corners(rows, w, h):
    """Alpha from the rounded square's shape; near its edge the colour is forced to the square's own."""
    half, radius, c = 480 * SCALE * w / 1024, 216 * SCALE * w / 1024, (w - 1) / 2
    for y in range(h):
        line, dy = rows[y], abs(y - c) - (half - radius)
        for x in range(w):
            dx = abs(x - c) - (half - radius)
            if dx <= 0 or dy <= 0:
                d = max(dx, dy) - radius
            else:
                d = (dx * dx + dy * dy) ** 0.5 - radius
            if d >= 0.5:
                line[4 * x:4 * x + 4] = b"\x00\x00\x00\x00"
            elif d > -2.5:
                line[4 * x:4 * x + 3] = bytes(BACKGROUND)
                line[4 * x + 3] = max(0, min(255, round((0.5 - d) * 255)))


def main():
    if sys.platform != "darwin":
        sys.exit(__doc__)
    tmp = tempfile.mkdtemp()
    subprocess.run(["qlmanage", "-t", "-s", "1024", "-o", tmp, os.path.join(ASSETS, "logo.svg")],
                   check=True, capture_output=True)
    w, h, rows = read_png(os.path.join(tmp, "logo.svg.png"))
    cut_corners(rows, w, h)
    master = os.path.join(tmp, "master.png")
    write_png(master, w, h, rows)

    def resize(n, out):
        subprocess.run(["sips", "-z", str(n), str(n), master, "--out", out], check=True, capture_output=True)

    iconset = os.path.join(tmp, "icon.iconset")
    os.makedirs(iconset)
    for n in (16, 32, 128, 256, 512):
        resize(n, os.path.join(iconset, f"icon_{n}x{n}.png"))
        resize(n * 2, os.path.join(iconset, f"icon_{n}x{n}@2x.png"))
    subprocess.run(["iconutil", "-c", "icns", iconset, "-o", os.path.join(ASSETS, "icon.icns")], check=True)
    resize(256, os.path.join(ASSETS, "icon-256.png"))
    resize(64, os.path.join(ASSETS, "icon-64.png"))     # shown on the window's first screen
    resize(512, os.path.join(ASSETS, "logo.png"))
    sizes, blobs = (16, 32, 48, 64, 128, 256), []
    for n in sizes:
        out = os.path.join(tmp, f"ico-{n}.png")
        resize(n, out)
        blobs.append(open(out, "rb").read())
    head, offset = struct.pack("<HHH", 0, 1, len(sizes)), 6 + 16 * len(sizes)
    for n, blob in zip(sizes, blobs):
        head += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    open(os.path.join(ASSETS, "icon.ico"), "wb").write(head + b"".join(blobs))
    print("rebuilt icon.icns, icon.ico, icon-256.png, icon-64.png and logo.png in", os.path.normpath(ASSETS))


if __name__ == "__main__":
    main()
