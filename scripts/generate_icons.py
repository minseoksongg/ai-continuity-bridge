"""Generate 4x4 SSAA SDF anti-aliased icons (16, 48, 128, 256) for Desktop and Browser Extension."""
from __future__ import annotations

import math
import pathlib
import struct
import zlib


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _sd_rounded_box(px: float, py: float, bx: float, by: float, r: float) -> float:
    qx = abs(px) - bx + r
    qy = abs(py) - by + r
    out_d = math.hypot(max(qx, 0.0), max(qy, 0.0))
    in_d = min(max(qx, qy), 0.0)
    return out_d + in_d - r


def _sd_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    h = _clamp((pax * bax + pay * bay) / denom) if denom > 1e-9 else 0.0
    return math.hypot(pax - bax * h, pay - bay * h)


def _sample_icon(u: float, v: float) -> tuple[float, float, float, float]:
    """Sample normalized [-1, 1] icon coordinate returning premultiplied-ready (r, g, b, a) in 0..255."""
    # Rounded obsidian squircle container
    d_box = _sd_rounded_box(u, v, 0.88, 0.88, 0.24)
    if d_box > 0.03:
        return (0.0, 0.0, 0.0, 0.0)

    box_alpha = 1.0 - _smoothstep(-0.015, 0.015, d_box)

    # Subtle diagonal obsidian-slate wash (#121620 -> #1b2230)
    t_bg = _clamp((u + v + 2.0) * 0.25)
    r = 16.0 + 11.0 * t_bg
    g = 19.0 + 14.0 * t_bg
    b = 27.0 + 19.0 * t_bg

    # Subtle 1px inner border rim
    rim = math.exp(-((abs(d_box + 0.025) / 0.022) ** 2)) * 0.22
    r += 160.0 * rim
    g += 175.0 * rim
    b += 200.0 * rim

    # Bridge arch centered at (0.0, 0.26), radius 0.50, upper semicircle (v <= 0.26)
    cy = 0.24
    arch_r = 0.50
    dx = u
    dy = v - cy
    if dy <= 0.0:
        d_arch = abs(math.hypot(dx, dy) - arch_r)
    else:
        d_arch = min(math.hypot(u + arch_r, dy), math.hypot(u - arch_r, dy))

    stroke_w = 0.088
    arch_mask = 1.0 - _smoothstep(stroke_w - 0.022, stroke_w + 0.022, d_arch)

    # Horizontal subtle deck baseline connecting the two piers
    d_deck = _sd_segment(u, v, -0.48, cy, 0.48, cy)
    deck_mask = (1.0 - _smoothstep(0.032, 0.062, d_deck)) * 0.42

    # Two endpoint conversation nodes at (-0.50, cy) and (+0.50, cy)
    d_nodes = min(math.hypot(u + arch_r, v - cy), math.hypot(u - arch_r, v - cy))
    node_mask = 1.0 - _smoothstep(0.145, 0.18, d_nodes)

    # Celadon-slate accent for arch (OKLCH hue ~218 -> RGB ~ 118, 174, 214)
    ar_r, ar_g, ar_b = 118.0, 176.0, 216.0
    m_arch = _clamp(max(arch_mask, deck_mask))
    r = r * (1.0 - m_arch) + ar_r * m_arch
    g = g * (1.0 - m_arch) + ar_g * m_arch
    b = b * (1.0 - m_arch) + ar_b * m_arch

    # Warm paper white for anchor nodes (#f5f4f0)
    nd_r, nd_g, nd_b = 244.0, 243.0, 238.0
    r = r * (1.0 - node_mask) + nd_r * node_mask
    g = g * (1.0 - node_mask) + nd_g * node_mask
    b = b * (1.0 - node_mask) + nd_b * node_mask

    return (_clamp(r, 0, 255), _clamp(g, 0, 255), _clamp(b, 0, 255), _clamp(box_alpha * 255.0, 0, 255))


def write_png(path: pathlib.Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[bytes] = []
    grid = 4
    sub_offsets = [(i + 0.5) / grid for i in range(grid)]

    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            acc_r = acc_g = acc_b = acc_a = 0.0
            w_rgb = 0.0
            for oy in sub_offsets:
                v = ((y + oy) / size) * 2.0 - 1.0
                for ox in sub_offsets:
                    u = ((x + ox) / size) * 2.0 - 1.0
                    sr, sg, sb, sa = _sample_icon(u, v)
                    alpha_w = sa / 255.0
                    acc_r += sr * alpha_w
                    acc_g += sg * alpha_w
                    acc_b += sb * alpha_w
                    w_rgb += alpha_w
                    acc_a += sa
            samples = float(grid * grid)
            final_a = int(round(acc_a / samples))
            if final_a <= 0 or w_rgb <= 1e-6:
                row.extend((0, 0, 0, 0))
            else:
                row.extend(
                    (
                        int(round(_clamp(acc_r / w_rgb, 0, 255))),
                        int(round(_clamp(acc_g / w_rgb, 0, 255))),
                        int(round(_clamp(acc_b / w_rgb, 0, 255))),
                        final_a,
                    )
                )
        rows.append(bytes(row))

    raw_data = b"".join(rows)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_data, 9))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png_bytes)


def main() -> None:
    icons_dir = (
        pathlib.Path(__file__).resolve().parent.parent / "extension" / "icons"
    )
    for sz in (16, 48, 128):
        out = icons_dir / f"icon-{sz}.png"
        write_png(out, sz)
        print(f"Generated {out} ({sz}x{sz}, {out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
