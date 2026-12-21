"""Generate custom multi-resolution app icons (.ico, .png, .svg) with zero external dependencies."""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "assets"
PUBLIC_DIR = REPO_ROOT / "frontend" / "public"

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" fill="none">
  <defs>
    <linearGradient id="bg" x1="28" y1="228" x2="228" y2="28" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#2a1638"/>
      <stop offset="38%" stop-color="#9e2267"/>
      <stop offset="72%" stop-color="#e1306c"/>
      <stop offset="100%" stop-color="#f77737"/>
    </linearGradient>
    <linearGradient id="rim" x1="128" y1="8" x2="128" y2="248" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0.04"/>
    </linearGradient>
    <mask id="cut">
      <rect width="256" height="256" fill="white"/>
      <line x1="58" y1="58" x2="198" y2="198" stroke="black" stroke-width="34" stroke-linecap="round"/>
    </mask>
  </defs>
  <rect x="8" y="8" width="240" height="240" rx="56" fill="url(#bg)"/>
  <rect x="10" y="10" width="236" height="236" rx="54" stroke="url(#rim)" stroke-width="4"/>
  <path
    d="M84 58H172C180.837 58 188 65.1634 188 74V198C188 202.9 182.4 205.7 178.5 202.8L128 164.5L77.5 202.8C73.6 205.7 68 202.9 68 198V74C68 65.1634 75.1634 58 84 58Z"
    fill="#ffffff"
    mask="url(#cut)"
  />
  <line x1="60" y1="60" x2="196" y2="196" stroke="#ffffff" stroke-width="18" stroke-linecap="round"/>
</svg>
"""


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _sdf_rounded_box(px: float, py: float, cx: float, cy: float, hx: float, hy: float, r: float) -> float:
    qx = abs(px - cx) - (hx - r)
    qy = abs(py - cy) - (hy - r)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - r


def _sdf_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    h = _clamp((pax * bax + pay * bay) / denom) if denom > 0 else 0.0
    return math.hypot(pax - bax * h, pay - bay * h)


def _sdf_triangle_notch(px: float, py: float) -> float:
    # Bottom V-notch cut out of the bookmark ribbon: vertices (74, 206), (128, 164), (182, 206)
    # Return negative inside the cutout notch, positive outside.
    # Mirror horizontally around x=128
    mx = abs(px - 128.0)
    # Line from (0, 164) to (54, 206): y_edge = 164 + (42/54)*mx
    # Below y_edge and below y=212 is inside the notch
    dx, dy = 54.0, 42.0
    length = math.hypot(dx, dy)
    # Normal pointing inward (down-left in mirrored coords): (-dy, dx) / length
    signed_edge = (-(mx) * dy + (py - 164.0) * dx) / length
    # Wait: at (mx=0, py=190): signed_edge = +26*54/length > 0 (inside notch)
    # At (mx=30, py=164): signed_edge = -30*42/length < 0 (outside notch, inside ribbon)
    return -signed_edge


def _sdf_bookmark(px: float, py: float) -> float:
    # Outer rounded rectangle of bookmark: x in [68, 188], y in [58, 204], r=16
    box = _sdf_rounded_box(px, py, 128.0, 131.0, 60.0, 73.0, 16.0)
    # Subtract the bottom V-notch: intersection of box with complement of notch
    notch_dist = _sdf_triangle_notch(px, py)  # negative inside notch
    return max(box, -notch_dist)


def _bg_gradient(px: float, py: float) -> tuple[float, float, float]:
    # Diagonal gradient from bottom-left (28, 228) to top-right (228, 28)
    dx, dy = 200.0, -200.0
    t = _clamp(((px - 28.0) * dx + (py - 228.0) * dy) / (dx * dx + dy * dy))
    stops = (
        (0.00, (42.0, 22.0, 56.0)),
        (0.38, (158.0, 34.0, 103.0)),
        (0.72, (225.0, 48.0, 108.0)),
        (1.00, (247.0, 119.0, 55.0)),
    )
    for idx in range(len(stops) - 1):
        t0, c0 = stops[idx]
        t1, c1 = stops[idx + 1]
        if t <= t1:
            u = (t - t0) / (t1 - t0)
            return (
                _lerp(c0[0], c1[0], u),
                _lerp(c0[1], c1[1], u),
                _lerp(c0[2], c1[2], u),
            )
    return stops[-1][1]


def _render_rgba(size: int) -> bytes:
    # 4x4 supersampling for small sizes, 2x2 for large sizes -> crisp AA everywhere
    samples = 4 if size <= 64 else 2
    inv_s = 1.0 / samples
    inv_n = 1.0 / (samples * samples)
    scale = 256.0 / size

    out = bytearray(size * size * 4)
    pos = 0
    for y in range(size):
        for x in range(size):
            r_acc = g_acc = b_acc = a_acc = 0.0
            for sy in range(samples):
                py = (y + (sy + 0.5) * inv_s) * scale
                for sx in range(samples):
                    px = (x + (sx + 0.5) * inv_s) * scale

                    d_bg = _sdf_rounded_box(px, py, 128.0, 128.0, 120.0, 120.0, 56.0)
                    if d_bg > 0.5:
                        continue
                    bg_alpha = _clamp(0.5 - d_bg)
                    cr, cg, cb = _bg_gradient(px, py)

                    # Subtle top-weighted inner glass rim
                    if -6.0 <= d_bg <= 0.0:
                        rim_t = _clamp(1.0 - (py - 8.0) / 240.0)
                        rim_a = (0.04 + 0.24 * rim_t) * _clamp(1.0 - abs(d_bg + 2.5) / 2.2)
                        cr = _lerp(cr, 255.0, rim_a)
                        cg = _lerp(cg, 255.0, rim_a)
                        cb = _lerp(cb, 255.0, rim_a)

                    # Subtle drop shadow under white glyph for crisp depth
                    d_slash_sh = _sdf_segment(px, py - 4.0, 60.0, 60.0, 196.0, 196.0) - 9.0
                    d_bm_sh = _sdf_bookmark(px, py - 4.0)
                    d_glyph_sh = min(d_slash_sh, d_bm_sh)
                    if d_glyph_sh < 8.0:
                        sh_a = 0.22 * _clamp(1.0 - max(d_glyph_sh, 0.0) / 8.0)
                        cr *= 1.0 - sh_a
                        cg *= 1.0 - sh_a
                        cb *= 1.0 - sh_a

                    # Bookmark ribbon masked by diagonal knockout channel
                    d_cut = _sdf_segment(px, py, 58.0, 58.0, 198.0, 198.0) - 17.5
                    d_bm = max(_sdf_bookmark(px, py), -d_cut)
                    bm_alpha = _clamp(0.5 - d_bm)

                    # Crisp white diagonal unsave slash
                    d_slash = _sdf_segment(px, py, 60.0, 60.0, 196.0, 196.0) - 9.2
                    slash_alpha = _clamp(0.5 - d_slash)

                    fg_alpha = max(bm_alpha, slash_alpha)
                    if fg_alpha > 0.0:
                        cr = _lerp(cr, 255.0, fg_alpha)
                        cg = _lerp(cg, 255.0, fg_alpha)
                        cb = _lerp(cb, 255.0, fg_alpha)

                    r_acc += cr * bg_alpha
                    g_acc += cg * bg_alpha
                    b_acc += cb * bg_alpha
                    a_acc += bg_alpha

            alpha = a_acc * inv_n
            if alpha > 0.0:
                inv_a = 1.0 / (alpha * samples * samples)
                out[pos] = int(_clamp(r_acc * inv_a, 0.0, 255.0) + 0.5)
                out[pos + 1] = int(_clamp(g_acc * inv_a, 0.0, 255.0) + 0.5)
                out[pos + 2] = int(_clamp(b_acc * inv_a, 0.0, 255.0) + 0.5)
                out[pos + 3] = int(_clamp(alpha * 255.0, 0.0, 255.0) + 0.5)
            pos += 4
    return bytes(out)


def _encode_png(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        start = y * stride
        raw.extend(rgba[start : start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _encode_ico(png_entries: list[tuple[int, bytes]]) -> bytes:
    count = len(png_entries)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    directory = bytearray()
    payload = bytearray()
    for size, png_data in png_entries:
        dim = 0 if size >= 256 else size
        directory.extend(
            struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_data), offset)
        )
        payload.extend(png_data)
        offset += len(png_data)
    return header + bytes(directory) + bytes(payload)


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)

    png_entries: list[tuple[int, bytes]] = []
    png_256 = b""
    for size in ICO_SIZES:
        rgba = _render_rgba(size)
        png_bytes = _encode_png(size, size, rgba)
        png_entries.append((size, png_bytes))
        if size == 256:
            png_256 = png_bytes

    ico_bytes = _encode_ico(png_entries)
    (ASSETS_DIR / "icon.ico").write_bytes(ico_bytes)
    (PUBLIC_DIR / "favicon.ico").write_bytes(ico_bytes)
    (PUBLIC_DIR / "icon-256.png").write_bytes(png_256)
    (PUBLIC_DIR / "icon.svg").write_text(ICON_SVG, encoding="utf-8")
    (PUBLIC_DIR / "manifest.webmanifest").write_text(
        '{\n'
        '  "name": "Instagram Unsave",\n'
        '  "short_name": "IG Unsave",\n'
        '  "start_url": "/",\n'
        '  "display": "standalone",\n'
        '  "background_color": "#111318",\n'
        '  "theme_color": "#111318",\n'
        '  "icons": [\n'
        '    { "src": "/icon-256.png", "sizes": "256x256", "type": "image/png" },\n'
        '    { "src": "/icon.svg", "sizes": "any", "type": "image/svg+xml" }\n'
        '  ]\n'
        '}\n',
        encoding="utf-8",
    )
    print(f"Generated assets/icon.ico ({len(ico_bytes)} B) and frontend/public icons.")


if __name__ == "__main__":
    main()
