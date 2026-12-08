#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import gem12_ctl as ctl


def assert_valid_png(tc: unittest.TestCase, path: Path, exp_w: int, exp_h: int) -> None:
    data = path.read_bytes()
    tc.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"), f"{path} missing PNG header")
    w, h = struct.unpack(">II", data[16:24])
    tc.assertEqual((w, h), (exp_w, exp_h), f"{path} dimensions mismatch")


class CompilerTests(unittest.TestCase):
    def test_compile_all_layouts_and_themes(self) -> None:
        for theme in ("obsidian-cyan", "amber-crt", "mono-contrast"):
            with tempfile.TemporaryDirectory() as td:
                cfg_dir = Path(td) / "etc"
                run_dir = Path(td) / "run"
                (cfg_dir / "pages.d").mkdir(parents=True)
                (cfg_dir / "busd.json").write_text(
                    json.dumps({"theme": theme, "switch_time": 12, "refresh": 1}),
                    encoding="utf-8",
                )

                # Page 1: hero-rings
                p1 = json.loads((ROOT / "examples/pages.d/10-pve-overview.example.json").read_text())
                (cfg_dir / "pages.d/10-pve-overview.json").write_text(json.dumps(p1), encoding="utf-8")

                # Page 2: list-4
                p2 = json.loads((ROOT / "examples/pages.d/20-pve-guests.example.json").read_text())
                (cfg_dir / "pages.d/20-pve-guests.json").write_text(json.dumps(p2), encoding="utf-8")

                # Page 3: grid-2x3
                p3 = json.loads((ROOT / "examples/pages.d/30-llm.example.json").read_text())
                p3["enabled"] = True
                (cfg_dir / "pages.d/30-llm.json").write_text(json.dumps(p3), encoding="utf-8")

                # Page 4: split-2col
                p4 = {
                    "id": "split-demo",
                    "enabled": True,
                    "title": "Split Demo",
                    "template": "split-2col",
                    "hero": {
                        "widget": "ring",
                        "title": "LOAD",
                        "key": "d_load_txt",
                        "value_key": "d_load_pct",
                        "thresholds": {"warn": 70, "danger": 90},
                    },
                    "rows": [
                        {"title": "Row 1", "col1_key": "d_r1", "col2_key": "d_r1b"},
                    ],
                }
                (cfg_dir / "pages.d/40-split.json").write_text(json.dumps(p4), encoding="utf-8")

                # Page 5: list-2col (12-slot high-density grid)
                p5 = {
                    "id": "dense-list",
                    "enabled": True,
                    "title": "Dense Fleet",
                    "template": "list-2col",
                    "rows": [
                        {
                            "online_key": f"pve_guest_{i}_online",
                            "offline_key": f"pve_guest_{i}_offline",
                            "name_key": f"pve_guest_{i}_name",
                            "col1_key": f"pve_guest_{i}_cpu",
                            "col2_key": f"pve_guest_{i}_mem",
                            "value_key": f"pve_guest_{i}_mem_pct",
                            "thresholds": {"warn": 75, "danger": 90},
                        }
                        for i in range(12)
                    ],
                }
                (cfg_dir / "pages.d/50-dense.json").write_text(json.dumps(p5), encoding="utf-8")

                mon_path, changed = ctl.compile_all(cfg_dir, run_dir)
                self.assertTrue(changed)
                self.assertTrue(mon_path.exists())

                mon = json.loads(mon_path.read_text(encoding="utf-8"))
                self.assertEqual(len(mon["diy"]), 5)
                self.assertEqual(mon["mianban"], [1, 2, 3, 4, 5])
                self.assertEqual(mon["setup"]["switchTime"], "12")

                # Verify all generated PNG backdrops and sprites
                compiled_dir = run_dir / "compiled"
                for page in mon["diy"]:
                    assert_valid_png(self, compiled_dir / page["img"], 960, 376)
                    for s in page["sensor"]:
                        if s.get("pic"):
                            self.assertTrue((compiled_dir / s["pic"]).exists(), f"missing sprite {s['pic']}")

                # Verify threshold rules exported
                rules = json.loads((compiled_dir / "thresholds.json").read_text(encoding="utf-8"))
                vkeys = {r["value_key"] for r in rules}
                self.assertIn("pve_cpu_pct", vkeys)
                self.assertIn("pve_storage0_pct", vkeys)
                self.assertIn("llm_vram_pct", vkeys)
                self.assertIn("d_load_pct", vkeys)

                # Verify static labels written
                labels = (run_dir / "sensors/_labels.txt").read_text(encoding="utf-8")
                self.assertIn("PVE · Host", labels)

                # Second compile with identical inputs reports changed=False
                _, changed2 = ctl.compile_all(cfg_dir, run_dir)
                self.assertFalse(changed2)


if __name__ == "__main__":
    unittest.main()
