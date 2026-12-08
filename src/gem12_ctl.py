#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""GEM12 Screen Bus CLI & Declarative UI Compiler (gem12-ctl).

Compiles coordinate-free declarative page JSON files (/etc/gem12/pages.d/*.json)
into asterctl-native 960x376 monitor.json configurations plus procedural 2x SSAA
PNG backdrops, gradient progress bars, and circular ring arc sprites.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gem12_png as png

DISPLAY_W = 960
DISPLAY_H = 376

DEFAULT_CONFIG_DIR = "/etc/gem12"
DEFAULT_RUN_DIR = "/run/gem12"
DEFAULT_ASTERCTL = "/opt/gem12/bin/asterctl"
DEFAULT_DEVICE = "/dev/gem12-lcd"

THEMES: Dict[str, Dict[str, str]] = {
    "obsidian-cyan": {
        "canvas_bg": "#070B12",
        "card_bg": "#101724",
        "card_border": "#1F2D42",
        "track_bg": "#1B2638",
        "divider": "#1A2538",
        "accent": "#38BDF8",
        "accent_end": "#0EA5E9",
        "ok": "#34D399",
        "ok_end": "#10B981",
        "warn": "#FBBF24",
        "warn_end": "#F59E0B",
        "danger": "#F87171",
        "danger_end": "#EF4444",
        "text_primary": "#F1F5F9",
        "text_secondary": "#CBD5E1",
        "text_muted": "#7B8FA6",
        "dot_inactive": "#334155",
        "font_ui": "DejaVuSans-Bold",
        "font_regular": "DejaVuSans",
        "font_num": "DejaVuSansMono-Bold",
    },
    "amber-crt": {
        "canvas_bg": "#0B0907",
        "card_bg": "#17130E",
        "card_border": "#33281B",
        "track_bg": "#261E14",
        "divider": "#2E2418",
        "accent": "#F59E0B",
        "accent_end": "#D97706",
        "ok": "#84CC16",
        "ok_end": "#65A30D",
        "warn": "#FBBF24",
        "warn_end": "#EA580C",
        "danger": "#F87171",
        "danger_end": "#DC2626",
        "text_primary": "#FEF3C7",
        "text_secondary": "#FDE68A",
        "text_muted": "#A68B64",
        "dot_inactive": "#443726",
        "font_ui": "DejaVuSans-Bold",
        "font_regular": "DejaVuSans",
        "font_num": "DejaVuSansMono-Bold",
    },
    "mono-contrast": {
        "canvas_bg": "#000000",
        "card_bg": "#0D0D0D",
        "card_border": "#303030",
        "track_bg": "#222222",
        "divider": "#262626",
        "accent": "#FFFFFF",
        "accent_end": "#D4D4D4",
        "ok": "#4ADE80",
        "ok_end": "#22C55E",
        "warn": "#FACC15",
        "warn_end": "#EAB308",
        "danger": "#F87171",
        "danger_end": "#EF4444",
        "text_primary": "#FFFFFF",
        "text_secondary": "#D4D4D4",
        "text_muted": "#8A8A8A",
        "dot_inactive": "#404040",
        "font_ui": "DejaVuSans-Bold",
        "font_regular": "DejaVuSans",
        "font_num": "DejaVuSansMono-Bold",
    },
}


def resolve_color(theme: Dict[str, str], spec: str | None, default_token: str = "text_primary") -> str:
    if not spec:
        return theme[default_token]
    if spec.startswith("#"):
        return spec
    return theme.get(spec, theme[default_token])


def resolve_gradient(theme: Dict[str, str], spec: str | None, default_token: str = "accent") -> Tuple[str, str]:
    token = spec or default_token
    if token.startswith("#"):
        return (token, token)
    c1 = theme.get(token, theme[default_token])
    c2 = theme.get(f"{token}_end", c1)
    return (c1, c2)


def text_sensor(
    label: str,
    x: int,
    y: int,
    w: int,
    h: int,
    font: str,
    size: int,
    color: str,
    align: str = "left",
    name: str = "",
) -> Dict[str, Any]:
    return {
        "mode": 1,
        "type": 7,
        "name": name or label,
        "label": label,
        "x": int(x),
        "y": int(y),
        "width": int(w),
        "height": int(h),
        "fontFamily": font,
        "fontSize": int(size),
        "fontColor": color,
        "textAlign": align,
    }


def progress_sensor(
    label: str,
    x: int,
    y: int,
    pic: str,
    min_val: float = 0.0,
    max_val: float = 100.0,
    name: str = "",
) -> Dict[str, Any]:
    return {
        "mode": 3,
        "name": name or label,
        "label": label,
        "x": int(x),
        "y": int(y),
        "direction": 1,
        "minValue": float(min_val),
        "maxValue": float(max_val),
        "pic": pic,
    }


def ring_sensor(
    label: str,
    x: int,
    y: int,
    size: int,
    pic: str,
    min_val: float = 0.0,
    max_val: float = 100.0,
    min_angle: int = -120,
    max_angle: int = 120,
    name: str = "",
) -> Dict[str, Any]:
    return {
        "mode": 2,
        "name": name or label,
        "label": label,
        "x": int(x),
        "y": int(y),
        "width": int(size),
        "height": int(size),
        "direction": 1,
        "minAngle": int(min_angle),
        "maxAngle": int(max_angle),
        "minValue": float(min_val),
        "maxValue": float(max_val),
        "xz_x": 0,
        "xz_y": 0,
        "pic": pic,
    }


class AssetRegistry:
    """Deduplicates and generates PNG sprite assets into compiled_dir."""

    def __init__(self, compiled_dir: Path, theme: Dict[str, str]) -> None:
        self.compiled_dir = compiled_dir
        self.img_dir = compiled_dir / "img"
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.theme = theme
        self.generated: set[str] = set()

    def ensure_bar(self, width: int, height: int, color_spec: str) -> str:
        c1, c2 = resolve_gradient(self.theme, color_spec, "accent")
        tag = f"bar_{width}x{height}_{c1.lstrip('#')}_{c2.lstrip('#')}.png"
        rel = f"img/{tag}"
        if rel not in self.generated:
            png.make_gradient_bar_png(
                str(self.img_dir / tag),
                width,
                height,
                png.parse_hex(c1),
                png.parse_hex(c2),
            )
            self.generated.add(rel)
        return rel

    def ensure_ring(self, size: int, thickness: int, color_spec: str) -> str:
        c1, c2 = resolve_gradient(self.theme, color_spec, "accent")
        tag = f"ring_{size}x{thickness}_{c1.lstrip('#')}_{c2.lstrip('#')}.png"
        rel = f"img/{tag}"
        if rel not in self.generated:
            # 240-deg arc matching asterctl minAngle=-120, maxAngle=120:
            # atan2 screen angles: start=150 deg (8 o'clock) -> end=390 deg (4 o'clock)
            png.make_ring_sprite_png(
                str(self.img_dir / tag),
                size,
                float(thickness),
                150.0,
                390.0,
                png.parse_hex(c1),
                png.parse_hex(c2),
            )
            self.generated.add(rel)
        return rel


class PageCompiler:
    def __init__(
        self,
        theme: Dict[str, str],
        assets: AssetRegistry,
        static_labels: Dict[str, str],
    ) -> None:
        self.theme = theme
        self.assets = assets
        self.static_labels = static_labels
        self.lbl_seq = 0

    def _add_static_text(
        self,
        sensors: List[Dict[str, Any]],
        page_id: str,
        text: str,
        x: int,
        y: int,
        w: int,
        h: int,
        font: str,
        size: int,
        color: str,
        align: str = "left",
    ) -> None:
        if not text:
            return
        self.lbl_seq += 1
        key = f"_lbl_{page_id}_{self.lbl_seq}"
        self.static_labels[key] = text
        sensors.append(text_sensor(key, x, y, w, h, font, size, color, align, name=f"label:{text}"))

    def _emit_threshold_text(
        self,
        sensors: List[Dict[str, Any]],
        key: str,
        x: int,
        y: int,
        w: int,
        h: int,
        font: str,
        size: int,
        color_spec: str | None,
        align: str,
        thresholds: Dict[str, Any] | None,
    ) -> None:
        if thresholds:
            for suffix, tok in (("__ok", "ok"), ("__warn", "warn"), ("__danger", "danger")):
                sensors.append(
                    text_sensor(f"{key}{suffix}", x, y, w, h, font, size, self.theme[tok], align)
                )
        else:
            sensors.append(
                text_sensor(
                    key, x, y, w, h, font, size, resolve_color(self.theme, color_spec, "text_primary"), align
                )
            )

    def _emit_threshold_bar(
        self,
        sensors: List[Dict[str, Any]],
        value_key: str,
        x: int,
        y: int,
        w: int,
        h: int,
        min_val: float,
        max_val: float,
        color_spec: str | None,
        thresholds: Dict[str, Any] | None,
    ) -> None:
        if thresholds:
            for suffix, tok in (("__ok", "ok"), ("__warn", "warn"), ("__danger", "danger")):
                pic = self.assets.ensure_bar(w, h, tok)
                sensors.append(progress_sensor(f"{value_key}{suffix}", x, y, pic, min_val, max_val))
        else:
            pic = self.assets.ensure_bar(w, h, color_spec or "accent")
            sensors.append(progress_sensor(value_key, x, y, pic, min_val, max_val))

    def _emit_threshold_ring(
        self,
        sensors: List[Dict[str, Any]],
        value_key: str,
        x: int,
        y: int,
        size: int,
        thickness: int,
        min_val: float,
        max_val: float,
        color_spec: str | None,
        thresholds: Dict[str, Any] | None,
    ) -> None:
        if thresholds:
            for suffix, tok in (("__ok", "ok"), ("__warn", "warn"), ("__danger", "danger")):
                pic = self.assets.ensure_ring(size, thickness, tok)
                sensors.append(ring_sensor(f"{value_key}{suffix}", x, y, size, pic, min_val, max_val))
        else:
            pic = self.assets.ensure_ring(size, thickness, color_spec or "accent")
            sensors.append(ring_sensor(value_key, x, y, size, pic, min_val, max_val))

    def _draw_chrome(
        self,
        canvas: png.Canvas,
        sensors: List[Dict[str, Any]],
        page: Dict[str, Any],
        page_idx: int,
        page_total: int,
    ) -> None:
        t = self.theme
        pid = page["id"]

        # Header accent bar & divider
        canvas.fill_rounded_rect(20, 18, 4, 28, 2, png.parse_hex(t["accent"]))
        canvas.fill_rect(20, 62, DISPLAY_W - 40, 1, png.parse_hex(t["divider"]))

        # Title
        title = str(page.get("title", pid))
        self._add_static_text(sensors, pid, title, 32, 12, 340, 36, t["font_ui"], 28, t["accent"], "left")

        # Provider status dot + subtitle OR custom header status badges (avoid overlap)
        provider = page.get("provider")
        if page.get("header_badges"):
            bx = 376
            for b in page["header_badges"][:4]:
                if b.get("online_key"):
                    sensors.append(text_sensor(b["online_key"], bx, 18, 18, 24, t["font_regular"], 16, t["ok"]))
                if b.get("offline_key"):
                    sensors.append(
                        text_sensor(b["offline_key"], bx, 18, 18, 24, t["font_regular"], 16, t["dot_inactive"])
                    )
                bw = int(b.get("width", 78))
                if b.get("label_key"):
                    sensors.append(
                        text_sensor(b["label_key"], bx + 18, 20, bw, 22, t["font_regular"], 14, t["text_secondary"])
                    )
                elif b.get("label"):
                    self._add_static_text(
                        sensors, pid, b["label"], bx + 18, 20, bw, 22, t["font_regular"], 14, t["text_secondary"]
                    )
                bx += bw + 24
        else:
            sub_x = 32
            if provider:
                sensors.append(text_sensor(f"{provider}_online_dot", 376, 17, 20, 26, t["font_regular"], 18, t["ok"]))
                sensors.append(
                    text_sensor(f"{provider}_offline_dot", 376, 17, 20, 26, t["font_regular"], 18, t["dot_inactive"])
                )
                sub_x = 398
            subtitle_key = page.get("subtitle_key")
            if subtitle_key:
                sensors.append(
                    text_sensor(subtitle_key, sub_x, 19, 340, 24, t["font_regular"], 15, t["text_secondary"], "left")
                )

        # Right clock (built-in asterctl DATE_h_m_s_1)
        sensors.append(
            text_sensor("DATE_h_m_s_1", DISPLAY_W - 210, 12, 190, 38, t["font_num"], 30, t["text_primary"], "right")
        )

        # Footer divider & summary slots (leave bottom y:348..374 dedicated to alert overlay)
        canvas.fill_rect(20, 316, DISPLAY_W - 40, 1, png.parse_hex(t["divider"]))
        footer = page.get("footer", [])
        slot_specs = [
            (24, 280, "left"),
            (315, 290, "center"),
            (615, 250, "right"),
        ]
        for idx, item in enumerate(footer[:3]):
            fx, fw, falign = slot_specs[idx]
            fkey = item["key"] if isinstance(item, dict) else str(item)
            fcol = resolve_color(t, item.get("color") if isinstance(item, dict) else None, "text_secondary")
            sensors.append(text_sensor(fkey, fx, 322, fw, 24, t["font_num"], 15, fcol, falign))

        # Page indicator dots on bottom right (static in backdrop)
        if page_total > 1:
            dot_r = 4.0
            dot_gap = 14
            total_w = (page_total - 1) * dot_gap
            start_x = DISPLAY_W - 24 - total_w
            cy = 334.0
            for i in range(page_total):
                col = png.parse_hex(t["accent"] if i == page_idx else t["dot_inactive"])
                canvas.fill_circle(start_x + i * dot_gap, cy, dot_r, col)

        # Global Alert Banner dedicated band (y:348..372, zero overlap with footer)
        for akey, atok in (("_alert_info", "accent"), ("_alert_warn", "warn"), ("_alert_error", "danger")):
            sensors.append(text_sensor(akey, 24, 348, DISPLAY_W - 48, 22, t["font_ui"], 15, t[atok], "left"))

    def _render_card(
        self,
        canvas: png.Canvas,
        sensors: List[Dict[str, Any]],
        page_id: str,
        card: Dict[str, Any],
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        t = self.theme
        widget = card.get("widget", "metric")
        accent = resolve_color(t, card.get("accent") or card.get("color"), "accent")

        # Card surface + top-left subtle accent pill
        canvas.fill_rounded_rect(x, y, w, h, 12, png.parse_hex(t["card_bg"]), png.parse_hex(t["card_border"]), 1)
        canvas.fill_rounded_rect(x + 14, y + 12, 3, 14, 1, png.parse_hex(accent))

        # Card title
        title = str(card.get("title", ""))
        self._add_static_text(sensors, page_id, title, x + 24, y + 8, w - 120, 22, t["font_ui"], 14, t["text_muted"])

        # Optional top-right sub-metric
        if card.get("sub_key"):
            sub_col = resolve_color(t, card.get("sub_color"), "text_secondary")
            sensors.append(
                text_sensor(card["sub_key"], x + w - 134, y + 8, 120, 22, t["font_num"], 15, sub_col, "right")
            )

        thresholds = card.get("thresholds")
        if widget == "bar":
            bar_w = w - 28
            bar_h = 10
            bar_x = x + 14
            bar_y = y + h - 22
            # Main readout above bar
            val_font_size = 22 if w < 260 else 26
            self._emit_threshold_text(
                sensors,
                card["key"],
                x + 16,
                y + 38,
                w - 32,
                34,
                t["font_num"],
                val_font_size,
                card.get("color", "text_primary"),
                "left",
                thresholds,
            )
            # Dark track on backdrop
            canvas.fill_rounded_rect(bar_x, bar_y, bar_w, bar_h, bar_h // 2, png.parse_hex(t["track_bg"]))
            self._emit_threshold_bar(
                sensors,
                card["value_key"],
                bar_x,
                bar_y,
                bar_w,
                bar_h,
                float(card.get("min", 0)),
                float(card.get("max", 100)),
                card.get("bar_color") or card.get("color", "accent"),
                thresholds,
            )
        else:
            # metric card
            val_size = 34 if h >= 110 else 28
            self._emit_threshold_text(
                sensors,
                card["key"],
                x + 16,
                y + 38,
                w - 32,
                44,
                t["font_num"],
                val_size,
                card.get("color", "text_primary"),
                "left",
                thresholds,
            )
            if card.get("caption_key"):
                sensors.append(
                    text_sensor(
                        card["caption_key"],
                        x + 16,
                        y + h - 28,
                        w - 32,
                        20,
                        t["font_num"],
                        14,
                        t["text_muted"],
                        "left",
                    )
                )

    def _render_ring_card(
        self,
        canvas: png.Canvas,
        sensors: List[Dict[str, Any]],
        page_id: str,
        ring: Dict[str, Any],
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        t = self.theme
        canvas.fill_rounded_rect(x, y, w, h, 12, png.parse_hex(t["card_bg"]), png.parse_hex(t["card_border"]), 1)

        ring_size = min(w - 24, h - 42, 168)
        thickness = 14
        rx = x + (w - ring_size) // 2
        ry = y + 14

        # Draw dark 240-deg track directly onto backdrop
        canvas.fill_ring_arc(
            cx=rx + ring_size / 2.0,
            cy=ry + ring_size / 2.0,
            outer_r=ring_size / 2.0 - 2.0,
            thickness=float(thickness),
            start_deg=150.0,
            end_deg=390.0,
            color_start=png.parse_hex(t["track_bg"]),
        )

        # asterctl mode 2 (Fan) expects center coordinates (cx, cy)
        thresholds = ring.get("thresholds")
        self._emit_threshold_ring(
            sensors,
            ring["value_key"],
            rx + ring_size // 2,
            ry + ring_size // 2,
            ring_size,
            thickness,
            float(ring.get("min", 0)),
            float(ring.get("max", 100)),
            ring.get("color", "accent"),
            thresholds,
        )

        # Center hero value inside ring hole
        self._emit_threshold_text(
            sensors,
            ring["key"],
            rx + 18,
            ry + ring_size // 2 - 22,
            ring_size - 36,
            38,
            t["font_num"],
            28,
            ring.get("text_color", "text_primary"),
            "center",
            thresholds,
        )

        # Sub-value inside lower ring opening
        if ring.get("sub_key"):
            sensors.append(
                text_sensor(
                    ring["sub_key"],
                    rx + 12,
                    ry + ring_size // 2 + 18,
                    ring_size - 24,
                    22,
                    t["font_num"],
                    15,
                    resolve_color(t, ring.get("sub_color"), "text_secondary"),
                    "center",
                )
            )

        # Bottom label under ring
        title = str(ring.get("title", ""))
        self._add_static_text(
            sensors, page_id, title, x + 8, y + h - 32, w - 16, 22, t["font_ui"], 15, t["text_muted"], "center"
        )

    def _render_row(
        self,
        canvas: png.Canvas,
        sensors: List[Dict[str, Any]],
        page_id: str,
        row: Dict[str, Any],
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        t = self.theme
        canvas.fill_rounded_rect(x, y, w, h, 10, png.parse_hex(t["card_bg"]), png.parse_hex(t["card_border"]), 1)

        if row.get("online_key"):
            sensors.append(text_sensor(row["online_key"], x + 16, y + 13, 22, 26, t["font_regular"], 20, t["ok"]))
        if row.get("offline_key"):
            sensors.append(
                text_sensor(row["offline_key"], x + 16, y + 13, 22, 26, t["font_regular"], 20, t["dot_inactive"])
            )

        # Adaptive columns so both list-4 (920px) and split-2col (586px) fit cleanly
        compact = w < 700
        name_w = 220 if compact else 300
        if row.get("name_key"):
            sensors.append(
                text_sensor(row["name_key"], x + 46, y + 13, name_w, 26, t["font_ui"], 19 if compact else 20, t["text_primary"], "left")
            )
        elif row.get("title"):
            self._add_static_text(
                sensors, page_id, row["title"], x + 46, y + 13, name_w, 26, t["font_ui"], 19 if compact else 20, t["text_primary"], "left"
            )

        if compact:
            if row.get("col1_key"):
                sensors.append(
                    text_sensor(
                        row["col1_key"],
                        x + 270,
                        y + 14,
                        130,
                        24,
                        t["font_num"],
                        16,
                        resolve_color(t, row.get("col1_color"), "accent"),
                        "right",
                    )
                )
            if row.get("col2_key"):
                sensors.append(
                    text_sensor(
                        row["col2_key"],
                        x + 410,
                        y + 14,
                        w - 426,
                        24,
                        t["font_num"],
                        16,
                        resolve_color(t, row.get("col2_color"), "text_secondary"),
                        "right",
                    )
                )
        else:
            if row.get("col1_key"):
                sensors.append(
                    text_sensor(
                        row["col1_key"],
                        x + 360,
                        y + 14,
                        165,
                        24,
                        t["font_num"],
                        18,
                        resolve_color(t, row.get("col1_color"), "accent"),
                        "right",
                    )
                )
            if row.get("col2_key"):
                sensors.append(
                    text_sensor(
                        row["col2_key"],
                        x + 540,
                        y + 14,
                        205,
                        24,
                        t["font_num"],
                        18,
                        resolve_color(t, row.get("col2_color"), "text_secondary"),
                        "right",
                    )
                )
            if row.get("value_key"):
                bw, bh = 136, 10
                bx, by = x + w - bw - 18, y + (h - bh) // 2
                canvas.fill_rounded_rect(bx, by, bw, bh, bh // 2, png.parse_hex(t["track_bg"]))
                self._emit_threshold_bar(
                    sensors,
                    row["value_key"],
                    bx,
                    by,
                    bw,
                    bh,
                    float(row.get("min", 0)),
                    float(row.get("max", 100)),
                    row.get("bar_color", "accent"),
                    row.get("thresholds"),
                )

    def _render_compact_row(
        self,
        canvas: png.Canvas,
        sensors: List[Dict[str, Any]],
        page_id: str,
        row: Dict[str, Any],
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> None:
        """High-density row for list-2col (454x35 per slot, 12 items per screen)."""
        t = self.theme
        canvas.fill_rounded_rect(x, y, w, h, 8, png.parse_hex(t["card_bg"]), png.parse_hex(t["card_border"]), 1)

        if row.get("online_key"):
            sensors.append(text_sensor(row["online_key"], x + 9, y + 8, 16, 18, t["font_regular"], 14, t["ok"]))
        if row.get("offline_key"):
            sensors.append(
                text_sensor(row["offline_key"], x + 9, y + 8, 16, 18, t["font_regular"], 14, t["dot_inactive"])
            )

        if row.get("name_key"):
            sensors.append(
                text_sensor(row["name_key"], x + 26, y + 7, 164, 20, t["font_ui"], 14, t["text_primary"], "left")
            )
        elif row.get("title"):
            self._add_static_text(
                sensors, page_id, row["title"], x + 26, y + 7, 164, 20, t["font_ui"], 14, t["text_primary"], "left"
            )

        if row.get("col1_key"):
            sensors.append(
                text_sensor(
                    row["col1_key"],
                    x + 190,
                    y + 8,
                    64,
                    18,
                    t["font_num"],
                    13,
                    resolve_color(t, row.get("col1_color"), "accent"),
                    "right",
                )
            )

        if row.get("col2_key"):
            sensors.append(
                text_sensor(
                    row["col2_key"],
                    x + 258,
                    y + 8,
                    108,
                    18,
                    t["font_num"],
                    13,
                    resolve_color(t, row.get("col2_color"), "text_secondary"),
                    "right",
                )
            )

        if row.get("value_key"):
            bw, bh = 68, 7
            bx, by = x + w - bw - 12, y + (h - bh) // 2
            canvas.fill_rounded_rect(bx, by, bw, bh, bh // 2, png.parse_hex(t["track_bg"]))
            self._emit_threshold_bar(
                sensors,
                row["value_key"],
                bx,
                by,
                bw,
                bh,
                float(row.get("min", 0)),
                float(row.get("max", 100)),
                row.get("bar_color", "accent"),
                row.get("thresholds"),
            )

    def compile_page(
        self, page: Dict[str, Any], page_idx: int, page_total: int, compiled_dir: Path
    ) -> Dict[str, Any]:
        pid = page["id"]
        template = page.get("template", "grid-2x3")

        if template == "raw-aster":
            return {
                "id": pid,
                "name": page.get("title", pid),
                "img": page.get("img"),
                "sensor": page.get("sensor", []),
            }

        canvas = png.Canvas(DISPLAY_W, DISPLAY_H, png.parse_hex(self.theme["canvas_bg"]))
        sensors: List[Dict[str, Any]] = []
        self._draw_chrome(canvas, sensors, page, page_idx, page_total)

        if template == "hero-rings":
            # Left: 2 ring cards (each 206x232), Right: 2x2 cards (each 234x110)
            rings = page.get("rings", [])
            for idx, r in enumerate(rings[:2]):
                self._render_ring_card(canvas, sensors, pid, r, 20 + idx * 220, 72, 206, 234)
            cards = page.get("cards", [])
            for idx, c in enumerate(cards[:4]):
                col = idx % 2
                row_i = idx // 2
                self._render_card(canvas, sensors, pid, c, 460 + col * 246, 72 + row_i * 122, 234, 112)

        elif template == "grid-2x3":
            cards = page.get("cards", [])
            for idx, c in enumerate(cards[:6]):
                col = idx % 3
                row_i = idx // 3
                self._render_card(canvas, sensors, pid, c, 20 + col * 311, 72 + row_i * 122, 298, 112)

        elif template == "list-4":
            rows = page.get("rows", [])
            for idx, r in enumerate(rows[:4]):
                self._render_row(canvas, sensors, pid, r, 20, 72 + idx * 60, DISPLAY_W - 40, 52)

        elif template == "list-2col":
            # High-density 2 columns x 6 rows (up to 12 items, each 454x35, 5px gap)
            rows = page.get("rows", [])[:12]
            per_col = 6
            for idx, r in enumerate(rows):
                col = idx // per_col
                row_i = idx % per_col
                rx = 20 + col * 466
                ry = 71 + row_i * 40
                self._render_compact_row(canvas, sensors, pid, r, rx, ry, 454, 35)

        elif template == "split-2col":
            hero = page.get("hero", {})
            if hero.get("widget") == "ring":
                self._render_ring_card(canvas, sensors, pid, hero, 20, 72, 320, 234)
            else:
                self._render_card(canvas, sensors, pid, hero, 20, 72, 320, 234)
            rows = page.get("rows", [])
            for idx, r in enumerate(rows[:4]):
                self._render_row(canvas, sensors, pid, r, 354, 72 + idx * 60, 586, 52)

        else:
            raise ValueError(f"Unsupported page template {template!r} in page {pid!r}")

        bg_rel = f"img/bg_{pid}.png"
        canvas.save_png(str(compiled_dir / bg_rel))
        return {
            "id": pid,
            "name": page.get("title", pid),
            "img": bg_rel,
            "sensor": sensors,
        }


def load_busd_config(config_dir: Path) -> Dict[str, Any]:
    cfg_path = config_dir / "busd.json"
    if not cfg_path.exists():
        return {}
    with cfg_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_pages(config_dir: Path) -> List[Dict[str, Any]]:
    pages_dir = config_dir / "pages.d"
    pages: List[Dict[str, Any]] = []
    for p in sorted(glob.glob(str(pages_dir / "*.json"))):
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("enabled", True):
            pages.append(data)
    return pages


def extract_threshold_rules(pages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract threshold routing rules so gem12-busd can fan out __ok/__warn/__danger keys."""
    rules: List[Dict[str, Any]] = []
    for p in pages:
        for group in ("rings", "cards", "rows"):
            for item in p.get(group, []):
                th = item.get("thresholds")
                if not th:
                    continue
                vkey = item.get("value_key") or item.get("key")
                if not vkey:
                    continue
                rules.append(
                    {
                        "value_key": vkey,
                        "text_key": item.get("key"),
                        "min": float(item.get("min", 0.0)),
                        "warn": float(th["warn"]),
                        "danger": float(th["danger"]),
                    }
                )
        hero = p.get("hero")
        if isinstance(hero, dict) and hero.get("thresholds"):
            th = hero["thresholds"]
            rules.append(
                {
                    "value_key": hero.get("value_key") or hero.get("key"),
                    "text_key": hero.get("key"),
                    "min": float(hero.get("min", 0.0)),
                    "warn": float(th["warn"]),
                    "danger": float(th["danger"]),
                }
            )
    return rules


def compile_all(config_dir: Path, run_dir: Path) -> Tuple[Path, bool]:
    busd_cfg = load_busd_config(config_dir)
    theme_name = busd_cfg.get("theme", "obsidian-cyan")
    if theme_name not in THEMES:
        raise ValueError(f"Unknown theme {theme_name!r}; expected one of {sorted(THEMES)}")
    theme = THEMES[theme_name]

    pages = load_pages(config_dir)
    if not pages:
        raise ValueError(f"No enabled page JSON files found in {config_dir / 'pages.d'}")

    compiled_dir = run_dir / "compiled"
    sensors_dir = run_dir / "sensors"
    tmp_dir = run_dir / "tmp"
    compiled_dir.mkdir(parents=True, exist_ok=True)
    sensors_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    assets = AssetRegistry(compiled_dir, theme)
    static_labels: Dict[str, str] = {}
    compiler = PageCompiler(theme, assets, static_labels)

    diy: List[Dict[str, Any]] = []
    for idx, page in enumerate(pages):
        diy.append(compiler.compile_page(page, idx, len(pages), compiled_dir))

    switch_time = int(busd_cfg.get("switch_time", 15))
    refresh = int(busd_cfg.get("refresh", 1))
    monitor = {
        "setup": {
            "switchTime": str(switch_time if len(diy) > 1 else 0),
            "refresh": refresh,
        },
        "mianban": list(range(1, len(diy) + 1)),
        "diy": diy,
    }

    mon_path = compiled_dir / "monitor.json"
    new_json = json.dumps(monitor, indent=2, ensure_ascii=False) + "\n"
    old_hash = hashlib.sha256(mon_path.read_bytes()).hexdigest() if mon_path.exists() else ""
    new_hash = hashlib.sha256(new_json.encode("utf-8")).hexdigest()
    changed = old_hash != new_hash

    tmp_mon = tmp_dir / "monitor.json.tmp"
    tmp_mon.write_text(new_json, encoding="utf-8")
    os.replace(tmp_mon, mon_path)

    # Write static labels file for asterctl inotify pickup
    lbl_lines = "".join(f"{k}: {v}\n" for k, v in sorted(static_labels.items()))
    tmp_lbl = tmp_dir / "_labels.txt.tmp"
    tmp_lbl.write_text(lbl_lines, encoding="utf-8")
    os.replace(tmp_lbl, sensors_dir / "_labels.txt")

    # Export compiled threshold rules for gem12-busd
    rules = extract_threshold_rules(pages)
    tmp_rules = tmp_dir / "thresholds.json.tmp"
    tmp_rules.write_text(json.dumps(rules, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_rules, compiled_dir / "thresholds.json")

    return mon_path, changed


def cmd_compile(args: argparse.Namespace) -> int:
    mon_path, changed = compile_all(Path(args.config_dir), Path(args.run_dir))
    print(f"Compiled {mon_path} (changed={changed})")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    mon_path, changed = compile_all(Path(args.config_dir), Path(args.run_dir))
    print(f"Compiled {mon_path} (changed={changed})")
    if shutil.which("systemctl"):
        if changed or args.force:
            subprocess.run(["systemctl", "restart", "gem12-display.service"], check=True)
            print("Restarted gem12-display.service")
        else:
            print("No config change; skipped gem12-display.service restart")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    config_dir = Path(args.config_dir)
    run_dir = Path(args.run_dir)
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    mon_path, _ = compile_all(config_dir, run_dir)

    # Render each page separately with switchTime=0 so every page produces a crisp PNG
    mon = json.loads(mon_path.read_text(encoding="utf-8"))
    font_dir = str(config_dir / "fonts")
    sensor_path = str(run_dir / "sensors")
    work = run_dir / "tmp" / "preview_work"
    work.mkdir(parents=True, exist_ok=True)

    for idx, panel in enumerate(mon["diy"], 1):
        single = {
            "setup": {"switchTime": "0", "refresh": 1},
            "mianban": [1],
            "diy": [panel],
        }
        single_cfg = work / f"page_{idx}.json"
        single_cfg.write_text(json.dumps(single), encoding="utf-8")
        page_out = work / f"out_{idx}"
        if page_out.exists():
            shutil.rmtree(page_out)
        page_out.mkdir(parents=True, exist_ok=True)
        cmd = [
            args.asterctl,
            "--simulate",
            "--save",
            "--config",
            str(single_cfg),
            "--config-dir",
            str(run_dir / "compiled"),
            "--font-dir",
            font_dir,
            "--sensor-path",
            sensor_path,
        ]
        try:
            subprocess.run(cmd, cwd=str(page_out), timeout=3, check=False)
        except subprocess.TimeoutExpired:
            pass
        pngs = sorted((page_out / "out").glob("*.png")) if (page_out / "out").exists() else []
        if pngs:
            dest = out_dir / f"{idx:02d}-{panel['id']}.png"
            shutil.copy2(pngs[-1], dest)
            print(f"Rendered {dest}")
        else:
            print(f"WARNING: no PNG produced for page {panel['id']}", file=sys.stderr)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    busd_cfg = load_busd_config(Path(args.config_dir))
    host = busd_cfg.get("http_bind", "127.0.0.1")
    port = int(busd_cfg.get("http_port", 9180))
    if host == "0.0.0.0":
        host = "127.0.0.1"
    if shutil.which("systemctl"):
        for svc in ("gem12-busd.service", "gem12-display.service"):
            res = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
            print(f"{svc}: {res.stdout.strip() or res.stderr.strip()}")
    url = f"http://{host}:{port}/v1/state"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        print(json.dumps(state, indent=2, ensure_ascii=False))
    except urllib.error.URLError as e:
        print(f"busd state unreachable ({url}): {e}", file=sys.stderr)
        return 1
    return 0


def cmd_power(args: argparse.Namespace, turn_on: bool) -> int:
    if turn_on:
        subprocess.run([args.asterctl, "--device", args.device, "--on"], check=True)
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "start", "gem12-display.service"], check=True)
        print("Display turned ON")
    else:
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "stop", "gem12-display.service"], check=False)
        subprocess.run([args.asterctl, "--device", args.device, "--off"], check=True)
        print("Display turned OFF")
    return 0


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gem12-ctl", description="GEM12 Screen Bus CLI & UI Compiler")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    parser.add_argument("--asterctl", default=DEFAULT_ASTERCTL)
    parser.add_argument("--device", default=DEFAULT_DEVICE)

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("compile", help="Compile pages.d into /run/gem12/compiled/")
    p_sync = sub.add_parser("sync", help="Compile pages and reload gem12-display.service")
    p_sync.add_argument("--force", action="store_true")
    p_prev = sub.add_parser("preview", help="Offline render all enabled pages to PNGs")
    p_prev.add_argument("out_dir", nargs="?", default="/tmp/gem12-preview")
    sub.add_parser("status", help="Inspect service and bus provider state")
    sub.add_parser("on", help="Switch LCD on and start display service")
    sub.add_parser("off", help="Stop display service and switch LCD off")

    args = parser.parse_args(argv)
    if args.cmd == "compile":
        return cmd_compile(args)
    if args.cmd == "sync":
        return cmd_sync(args)
    if args.cmd == "preview":
        return cmd_preview(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "on":
        return cmd_power(args, True)
    if args.cmd == "off":
        return cmd_power(args, False)
    return 2


if __name__ == "__main__":
    sys.exit(main())
