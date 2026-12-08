#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Zero-dependency 2x supersampled anti-aliased PNG generator for 960x376 displays.

Uses only Python standard library (struct, zlib, math). Optimized by bulk-filling
rectangular interiors with bytearray slices and applying 2x2 supersampling only to
rounded corners, circular dots, and ring arcs so a full 960x376 backdrop renders
in tens of milliseconds.
"""

from __future__ import annotations

import math
import os
import struct
import zlib
from typing import Tuple

RGBA = Tuple[int, int, int, int]


def parse_hex(color: str, alpha: int = 255) -> RGBA:
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 6:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16), alpha)
    if len(s) == 8:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16), int(s[6:8], 16))
    raise ValueError(f"Invalid hex color: {color!r}")


def lerp_rgba(c1: RGBA, c2: RGBA, t: float) -> RGBA:
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (
        int(c1[0] + (c2[0] - c1[0]) * t + 0.5),
        int(c1[1] + (c2[1] - c1[1]) * t + 0.5),
        int(c1[2] + (c2[2] - c1[2]) * t + 0.5),
        int(c1[3] + (c2[3] - c1[3]) * t + 0.5),
    )


def _blend_pixel(buf: bytearray, idx: int, r: int, g: int, b: int, a: int) -> None:
    if a <= 0:
        return
    if a >= 255:
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = 255
        return
    da = buf[idx + 3]
    if da == 0:
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = a
        return
    inv = 255 - a
    out_a = a + (da * inv + 127) // 255
    if out_a == 0:
        return
    dr = buf[idx]
    dg = buf[idx + 1]
    db = buf[idx + 2]
    buf[idx] = (r * a + dr * da * inv // 255 + out_a // 2) // out_a
    buf[idx + 1] = (g * a + dg * da * inv // 255 + out_a // 2) // out_a
    buf[idx + 2] = (b * a + db * da * inv // 255 + out_a // 2) // out_a
    buf[idx + 3] = out_a


def encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    """Encode an RGBA bytearray into a standards-compliant PNG byte string."""
    stride = width * 4
    raw = bytearray((stride + 1) * height)
    mv_in = memoryview(rgba)
    mv_out = memoryview(raw)
    for y in range(height):
        dst = y * (stride + 1)
        src = y * stride
        mv_out[dst] = 0  # Filter type 0 (None)
        mv_out[dst + 1 : dst + 1 + stride] = mv_in[src : src + stride]

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


class Canvas:
    def __init__(self, width: int, height: int, bg: RGBA = (0, 0, 0, 0)) -> None:
        self.width = width
        self.height = height
        pixel = bytes(bg)
        self.buf = bytearray(pixel * (width * height))

    def fill_rect(self, x: int, y: int, w: int, h: int, color: RGBA) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x0 >= x1 or y0 >= y1 or color[3] <= 0:
            return
        if color[3] == 255:
            row_bytes = bytes(color) * (x1 - x0)
            stride = self.width * 4
            for py in range(y0, y1):
                start = py * stride + x0 * 4
                self.buf[start : start + len(row_bytes)] = row_bytes
            return
        r, g, b, a = color
        stride = self.width * 4
        for py in range(y0, y1):
            base = py * stride
            for px in range(x0, x1):
                _blend_pixel(self.buf, base + px * 4, r, g, b, a)

    def fill_rounded_rect(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        radius: int,
        fill: RGBA,
        border: RGBA | None = None,
        border_w: int = 1,
    ) -> None:
        if w <= 0 or h <= 0:
            return
        r = max(0, min(radius, w // 2, h // 2))
        if r == 0:
            self.fill_rect(x, y, w, h, fill)
            if border and border_w > 0:
                self.fill_rect(x, y, w, border_w, border)
                self.fill_rect(x, y + h - border_w, w, border_w, border)
                self.fill_rect(x, y + border_w, border_w, h - 2 * border_w, border)
                self.fill_rect(
                    x + w - border_w, y + border_w, border_w, h - 2 * border_w, border
                )
            return

        # Fast-fill interior bands that do not touch corners
        if border and border_w > 0:
            bw = min(border_w, r)
            # Outer strips along straight edges
            self.fill_rect(x + r, y, w - 2 * r, bw, border)
            self.fill_rect(x + r, y + h - bw, w - 2 * r, bw, border)
            self.fill_rect(x, y + r, bw, h - 2 * r, border)
            self.fill_rect(x + w - bw, y + r, bw, h - 2 * r, border)
            # Inner fill bands
            self.fill_rect(x + r, y + bw, w - 2 * r, r - bw, fill)
            self.fill_rect(x + r, y + h - r, w - 2 * r, r - bw, fill)
            self.fill_rect(x + bw, y + r, w - 2 * bw, h - 2 * r, fill)
        else:
            bw = 0
            self.fill_rect(x + r, y, w - 2 * r, r, fill)
            self.fill_rect(x + r, y + h - r, w - 2 * r, r, fill)
            self.fill_rect(x, y + r, w, h - 2 * r, fill)

        # 2x2 supersampled corner rendering
        r_out = float(r)
        r_in = max(0.0, r_out - float(bw))
        r_out_sq = r_out * r_out
        r_in_sq = r_in * r_in
        corners = (
            (x, y, x + r, y + r),  # top-left
            (x + w - r, y, x + w - r, y + r),  # top-right
            (x, y + h - r, x + r, y + h - r),  # bottom-left
            (x + w - r, y + h - r, x + w - r, y + h - r),  # bottom-right
        )
        offsets = (0.25, 0.75)
        stride = self.width * 4
        for bx, by, cx, cy in corners:
            for py in range(max(0, by), min(self.height, by + r)):
                base = py * stride
                for px in range(max(0, bx), min(self.width, bx + r)):
                    in_fill = 0
                    in_border = 0
                    for oy in offsets:
                        dy = (py + oy) - cy
                        dy2 = dy * dy
                        for ox in offsets:
                            dx = (px + ox) - cx
                            d2 = dx * dx + dy2
                            if d2 <= r_out_sq:
                                if border and bw > 0 and d2 > r_in_sq:
                                    in_border += 1
                                else:
                                    in_fill += 1
                    idx = base + px * 4
                    if in_fill:
                        _blend_pixel(
                            self.buf,
                            idx,
                            fill[0],
                            fill[1],
                            fill[2],
                            (fill[3] * in_fill) // 4,
                        )
                    if in_border and border:
                        _blend_pixel(
                            self.buf,
                            idx,
                            border[0],
                            border[1],
                            border[2],
                            (border[3] * in_border) // 4,
                        )

    def fill_circle(self, cx: float, cy: float, radius: float, color: RGBA) -> None:
        x0 = max(0, int(math.floor(cx - radius - 1)))
        y0 = max(0, int(math.floor(cy - radius - 1)))
        x1 = min(self.width, int(math.ceil(cx + radius + 1)))
        y1 = min(self.height, int(math.ceil(cy + radius + 1)))
        r2 = radius * radius
        offsets = (0.25, 0.75)
        stride = self.width * 4
        r, g, b, a = color
        for py in range(y0, y1):
            base = py * stride
            for px in range(x0, x1):
                hits = 0
                for oy in offsets:
                    dy = (py + oy) - cy
                    dy2 = dy * dy
                    for ox in offsets:
                        dx = (px + ox) - cx
                        if dx * dx + dy2 <= r2:
                            hits += 1
                if hits:
                    _blend_pixel(self.buf, base + px * 4, r, g, b, (a * hits) // 4)

    def fill_ring_arc(
        self,
        cx: float,
        cy: float,
        outer_r: float,
        thickness: float,
        start_deg: float,
        end_deg: float,
        color_start: RGBA,
        color_end: RGBA | None = None,
    ) -> None:
        """Draw a clockwise circular arc where 0 deg is 12 o'clock (or standard trig).

        Angle convention matches atan2(dy, dx) in degrees mapped to [0, 360)
        starting at 3 o'clock going clockwise (screen coordinates: +x right, +y down),
        with start_deg/end_deg normalized so sweep = end_deg - start_deg > 0.
        """
        if color_end is None:
            color_end = color_start
        inner_r = max(0.0, outer_r - thickness)
        r_out_sq = outer_r * outer_r
        r_in_sq = inner_r * inner_r
        sweep = end_deg - start_deg
        if sweep <= 0:
            return
        full_circle = sweep >= 359.9

        # Rounded end-cap centers for open arcs
        cap_r = thickness / 2.0
        cap_r_sq = cap_r * cap_r
        mid_r = (outer_r + inner_r) / 2.0
        s_rad = math.radians(start_deg)
        e_rad = math.radians(end_deg)
        sx, sy = cx + mid_r * math.cos(s_rad), cy + mid_r * math.sin(s_rad)
        ex, ey = cx + mid_r * math.cos(e_rad), cy + mid_r * math.sin(e_rad)

        x0 = max(0, int(math.floor(cx - outer_r - 2)))
        y0 = max(0, int(math.floor(cy - outer_r - 2)))
        x1 = min(self.width, int(math.ceil(cx + outer_r + 2)))
        y1 = min(self.height, int(math.ceil(cy + outer_r + 2)))
        offsets = (0.25, 0.75)
        stride = self.width * 4

        for py in range(y0, y1):
            base = py * stride
            for px in range(x0, x1):
                hits = 0
                t_acc = 0.0
                for oy in offsets:
                    fy = py + oy
                    dy = fy - cy
                    dy2 = dy * dy
                    for ox in offsets:
                        fx = px + ox
                        dx = fx - cx
                        d2 = dx * dx + dy2
                        inside = False
                        rel = 0.0
                        if r_in_sq <= d2 <= r_out_sq:
                            if full_circle:
                                inside = True
                                ang = math.degrees(math.atan2(dy, dx))
                                rel = ((ang - start_deg) % 360.0) / 360.0
                            else:
                                ang = math.degrees(math.atan2(dy, dx))
                                delta = (ang - start_deg) % 360.0
                                if delta <= sweep:
                                    inside = True
                                    rel = delta / sweep
                        if not inside and not full_circle:
                            if (fx - sx) ** 2 + (fy - sy) ** 2 <= cap_r_sq:
                                inside = True
                                rel = 0.0
                            elif (fx - ex) ** 2 + (fy - ey) ** 2 <= cap_r_sq:
                                inside = True
                                rel = 1.0
                        if inside:
                            hits += 1
                            t_acc += rel
                if hits:
                    c = lerp_rgba(color_start, color_end, t_acc / hits)
                    _blend_pixel(
                        self.buf, base + px * 4, c[0], c[1], c[2], (c[3] * hits) // 4
                    )

    def save_png(self, path: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "wb") as f:
            f.write(encode_png(self.width, self.height, self.buf))
        os.replace(tmp, path)


def make_gradient_bar_png(
    path: str, width: int, height: int, color_left: RGBA, color_right: RGBA
) -> None:
    """Generate a horizontal rounded-capsule gradient bar sprite for asterctl mode 3."""
    canvas = Canvas(width, height, (0, 0, 0, 0))
    r = height / 2.0
    r_sq = r * r
    cy = height / 2.0
    left_cx = r
    right_cx = width - r
    offsets = (0.25, 0.75)
    stride = width * 4

    for py in range(height):
        base = py * stride
        for px in range(width):
            if left_cx <= px + 0.25 and px + 0.75 <= right_cx:
                hits = 4
            else:
                hits = 0
                for oy in offsets:
                    fy = py + oy
                    for ox in offsets:
                        fx = px + ox
                        if fx < left_cx:
                            if (fx - left_cx) ** 2 + (fy - cy) ** 2 <= r_sq:
                                hits += 1
                        elif fx > right_cx:
                            if (fx - right_cx) ** 2 + (fy - cy) ** 2 <= r_sq:
                                hits += 1
                        else:
                            hits += 1
            if hits:
                t = px / max(1, width - 1)
                c = lerp_rgba(color_left, color_right, t)
                _blend_pixel(
                    canvas.buf, base + px * 4, c[0], c[1], c[2], (c[3] * hits) // 4
                )

    canvas.save_png(path)


def make_ring_sprite_png(
    path: str,
    size: int,
    thickness: float,
    start_deg: float,
    end_deg: float,
    color_start: RGBA,
    color_end: RGBA,
) -> None:
    """Generate a transparent circular arc sprite for asterctl mode 2."""
    canvas = Canvas(size, size, (0, 0, 0, 0))
    half = size / 2.0
    canvas.fill_ring_arc(
        cx=half,
        cy=half,
        outer_r=half - 2.0,
        thickness=thickness,
        start_deg=start_deg,
        end_deg=end_deg,
        color_start=color_start,
        color_end=color_end,
    )
    canvas.save_png(path)
