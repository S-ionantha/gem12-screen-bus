#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
import ipaddress
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import gem12_busd as busd


class BusdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.td.name) / "run"
        self.compiled_dir = self.run_dir / "compiled"
        self.compiled_dir.mkdir(parents=True)
        (self.compiled_dir / "thresholds.json").write_text(
            json.dumps(
                [
                    {
                        "value_key": "demo_cpu_pct",
                        "text_key": "demo_cpu_text",
                        "min": 0,
                        "warn": 70,
                        "danger": 90,
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.bus = busd.SensorBus(self.run_dir, self.compiled_dir)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_threshold_routing_and_stale(self) -> None:
        self.bus.update_provider("demo", {"cpu_pct": "82.5", "cpu_text": "82.5%"}, ttl_sec=5)
        txt = (self.run_dir / "sensors/demo.txt").read_text(encoding="utf-8")
        kv = dict(line.split(": ", 1) for line in txt.splitlines() if ": " in line)
        self.assertEqual(kv["demo_status"], "ONLINE")
        self.assertEqual(kv["demo_online_dot"], "●")
        self.assertEqual(kv["demo_cpu_pct__warn"], "82.5")
        self.assertEqual(kv["demo_cpu_pct__ok"], "0")
        self.assertEqual(kv["demo_cpu_pct__danger"], "0")
        self.assertEqual(kv["demo_cpu_text__warn"], "82.5%")
        self.assertEqual(kv["demo_cpu_text__ok"], "")

        # Simulate expiration
        self.bus._providers["demo"].updated_monotonic -= 10.0
        self.bus.tick_watchdog()
        txt2 = (self.run_dir / "sensors/demo.txt").read_text(encoding="utf-8")
        kv2 = dict(line.split(": ", 1) for line in txt2.splitlines() if ": " in line)
        self.assertEqual(kv2["demo_status"], "STALE")
        self.assertEqual(kv2["demo_offline_dot"], "○")
        self.assertEqual(kv2["demo_cpu_text"], "-")

    def test_http_push_alert_auth_and_cidr(self) -> None:
        allow = [ipaddress.ip_network("127.0.0.0/8")]
        handler = busd.make_handler(self.bus, allow, token="secret-token")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # Unauthorized POST rejected
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/push/nas",
                data=json.dumps({"ttl": 30, "fields": {"temp": "41C"}}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # Authorized push succeeds
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/push/nas",
                data=json.dumps({"ttl": 30, "fields": {"temp": "41C"}}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer secret-token",
                },
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=3) as resp:
                data = json.loads(resp.read().decode())
                self.assertTrue(data["ok"])
                self.assertEqual(data["keys"], 1)

            # Alert push & clear
            req3 = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/alert",
                data=json.dumps({"level": "warn", "source": "TEST", "text": "Disk 85%", "ttl": 30}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer secret-token",
                },
                method="POST",
            )
            with urllib.request.urlopen(req3, timeout=3) as resp:
                self.assertTrue(json.loads(resp.read().decode())["ok"])

            alert_txt = (self.run_dir / "sensors/_alert.txt").read_text(encoding="utf-8")
            self.assertIn("_alert_warn: [WARN:TEST] Disk 85%", alert_txt)

            req_del = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/alert",
                headers={"Authorization": "Bearer secret-token"},
                method="DELETE",
            )
            with urllib.request.urlopen(req_del, timeout=3) as resp:
                self.assertTrue(json.loads(resp.read().decode())["ok"])

            alert_txt2 = (self.run_dir / "sensors/_alert.txt").read_text(encoding="utf-8")
            self.assertIn("_alert_warn: \n", alert_txt2)

            # Health endpoint
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=3) as resp:
                h = json.loads(resp.read().decode())
                self.assertTrue(h["ok"])
                self.assertEqual(h["providers"], 1)
                self.assertFalse(h["active_alert"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cidr_rejection(self) -> None:
        allow = [ipaddress.ip_network("192.0.2.0/24")]
        handler = busd.make_handler(self.bus, allow, token=None)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=3)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
