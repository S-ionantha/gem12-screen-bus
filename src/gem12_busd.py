#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""GEM12 Screen Bus Daemon (gem12-busd).

Provides:
- Local pull provider scheduler (poll & daemon NDJSON modes)
- LAN HTTP push & global alert ingress (/v1/push/<id>, /v1/alert, /v1/health, /v1/state)
- CIDR allowlist & optional Bearer token authentication
- TTL anti-stale watchdog & automatic threshold coloring fan-out
- Atomic tmpfs writes to /run/gem12/sensors/*.txt for asterctl inotify ingestion
"""

from __future__ import annotations

import argparse
import glob
import hmac
import ipaddress
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("gem12-busd")


def sanitize_value(val: Any) -> str:
    s = "" if val is None else str(val)
    return s.replace("\r", " ").replace("\n", " ").strip()


def format_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


@dataclass
class ProviderEntry:
    provider_id: str
    fields: Dict[str, str] = field(default_factory=dict)
    updated_monotonic: float = 0.0
    updated_wall: str = ""
    ttl_sec: float = 30.0
    stale: bool = False


@dataclass
class AlertEntry:
    level: str
    source: str
    text: str
    expires_monotonic: float


class SensorBus:
    def __init__(self, run_dir: Path, compiled_dir: Path) -> None:
        self.run_dir = run_dir
        self.sensors_dir = run_dir / "sensors"
        self.tmp_dir = run_dir / "tmp"
        self.compiled_dir = compiled_dir
        self.sensors_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._providers: Dict[str, ProviderEntry] = {}
        self._alert: Optional[AlertEntry] = None
        self._last_written: Dict[str, str] = {}
        self._thresholds: List[Dict[str, Any]] = []
        self._thresholds_mtime: float = -1.0
        self._reload_thresholds_locked()

    def _reload_thresholds_locked(self) -> None:
        p = self.compiled_dir / "thresholds.json"
        if not p.exists():
            return
        try:
            mt = p.stat().st_mtime
            if mt != self._thresholds_mtime:
                self._thresholds = json.loads(p.read_text(encoding="utf-8"))
                self._thresholds_mtime = mt
        except Exception as e:
            log.warning("Failed to reload thresholds.json: %s", e)

    def _write_file_if_changed(self, filename: str, kv: Dict[str, str]) -> None:
        content = "".join(f"{k}: {v}\n" for k, v in sorted(kv.items()))
        if self._last_written.get(filename) == content:
            return
        tmp_path = self.tmp_dir / f"{filename}.tmp.{threading.get_ident()}"
        dst_path = self.sensors_dir / filename
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, dst_path)
        self._last_written[filename] = content

    def _apply_thresholds_locked(self, full_kv: Dict[str, str]) -> None:
        self._reload_thresholds_locked()
        for rule in self._thresholds:
            vkey = rule.get("value_key")
            tkey = rule.get("text_key")
            if not vkey or vkey not in full_kv:
                continue
            raw_v = full_kv.get(vkey, "")
            try:
                num = float(raw_v)
            except (ValueError, TypeError):
                continue
            warn = float(rule["warn"])
            danger = float(rule["danger"])
            min_v = float(rule.get("min", 0.0))
            if num >= danger:
                bucket = "danger"
            elif num >= warn:
                bucket = "warn"
            else:
                bucket = "ok"

            # Graphic value slots: inactive slots set to min_val (asterctl skips drawing)
            min_str = format_num(min_v)
            num_str = format_num(num)
            for b in ("ok", "warn", "danger"):
                full_kv[f"{vkey}__{b}"] = num_str if b == bucket else min_str

            # Text slots: inactive slots set to empty string
            if tkey and tkey != vkey and tkey in full_kv:
                tval = full_kv[tkey]
                for b in ("ok", "warn", "danger"):
                    full_kv[f"{tkey}__{b}"] = tval if b == bucket else ""

    def update_provider(self, provider_id: str, fields: Dict[str, Any], ttl_sec: float = 30.0) -> Tuple[int, float]:
        if not PROVIDER_RE.match(provider_id):
            raise ValueError(f"Invalid provider id: {provider_id!r}")
        ttl_clamped = max(5.0, min(86400.0, float(ttl_sec)))
        clean: Dict[str, str] = {}
        for k, v in fields.items():
            if not isinstance(k, str) or not KEY_RE.match(k):
                continue
            clean[k] = sanitize_value(v)

        now_m = time.monotonic()
        now_w = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            entry = ProviderEntry(
                provider_id=provider_id,
                fields=clean,
                updated_monotonic=now_m,
                updated_wall=now_w,
                ttl_sec=ttl_clamped,
                stale=False,
            )
            self._providers[provider_id] = entry
            self._flush_provider_locked(entry)
        return len(clean), time.time() + ttl_clamped

    def _flush_provider_locked(self, entry: ProviderEntry) -> None:
        pid = entry.provider_id
        kv: Dict[str, str] = {}
        if entry.stale:
            for k in entry.fields:
                kv[f"{pid}_{k}"] = "-"
            kv[f"{pid}_online_dot"] = ""
            kv[f"{pid}_offline_dot"] = "○"
            kv[f"{pid}_status"] = "STALE"
        else:
            for k, v in entry.fields.items():
                kv[f"{pid}_{k}"] = v
            kv[f"{pid}_online_dot"] = "●"
            kv[f"{pid}_offline_dot"] = ""
            kv[f"{pid}_status"] = "ONLINE"
        kv[f"{pid}_updated_at"] = entry.updated_wall
        self._apply_thresholds_locked(kv)
        self._write_file_if_changed(f"{pid}.txt", kv)

    def set_alert(self, level: str, source: str, text: str, ttl_sec: float = 60.0) -> float:
        lvl = level.lower().strip()
        if lvl not in ("info", "warn", "error"):
            raise ValueError("level must be one of info, warn, error")
        ttl_clamped = max(5.0, min(86400.0, float(ttl_sec)))
        src = sanitize_value(source)[:16]
        msg = sanitize_value(text)[:90]
        exp_m = time.monotonic() + ttl_clamped
        with self._lock:
            self._alert = AlertEntry(level=lvl, source=src, text=msg, expires_monotonic=exp_m)
            self._flush_alert_locked()
        return time.time() + ttl_clamped

    def clear_alert(self) -> None:
        with self._lock:
            self._alert = None
            self._flush_alert_locked()

    def _flush_alert_locked(self) -> None:
        kv = {"_alert_info": "", "_alert_warn": "", "_alert_error": ""}
        if self._alert is not None:
            tag = self._alert.level.upper()
            prefix = f"[{tag}:{self._alert.source}] " if self._alert.source else f"[{tag}] "
            kv[f"_alert_{self._alert.level}"] = f"{prefix}{self._alert.text}"
        self._write_file_if_changed("_alert.txt", kv)

    def tick_watchdog(self) -> None:
        now_m = time.monotonic()
        with self._lock:
            for entry in self._providers.values():
                if not entry.stale and (now_m - entry.updated_monotonic) > entry.ttl_sec:
                    entry.stale = True
                    log.warning("Provider %s marked STALE (ttl=%ss exceeded)", entry.provider_id, entry.ttl_sec)
                    self._flush_provider_locked(entry)
            if self._alert is not None and now_m >= self._alert.expires_monotonic:
                log.info("Active alert expired; clearing banner")
                self._alert = None
                self._flush_alert_locked()

    def snapshot_state(self) -> Dict[str, Any]:
        now_m = time.monotonic()
        with self._lock:
            provs = {}
            for pid, e in sorted(self._providers.items()):
                rem = max(0.0, e.ttl_sec - (now_m - e.updated_monotonic))
                provs[pid] = {
                    "status": "STALE" if e.stale else "ONLINE",
                    "updated_at": e.updated_wall,
                    "ttl_remaining_sec": round(rem, 1),
                    "keys": len(e.fields),
                }
            alert = None
            if self._alert is not None:
                alert = {
                    "level": self._alert.level,
                    "source": self._alert.source,
                    "text": self._alert.text,
                    "ttl_remaining_sec": round(max(0.0, self._alert.expires_monotonic - now_m), 1),
                }
            return {
                "ok": True,
                "providers": provs,
                "active_alert": alert,
            }


def make_handler(
    bus: SensorBus,
    allow_nets: List[ipaddress.IPv4Network | ipaddress.IPv6Network],
    token: Optional[str],
):
    class BusHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("HTTP %s - %s", self.client_address[0], fmt % args)

        def _client_allowed(self) -> bool:
            try:
                ip = ipaddress.ip_address(self.client_address[0])
            except ValueError:
                return False
            return any(ip in net for net in allow_nets)

        def _token_ok(self) -> bool:
            if not token:
                return True
            hdr = self.headers.get("Authorization", "")
            if not hdr.startswith("Bearer "):
                return False
            supplied = hdr[7:].strip()
            return hmac.compare_digest(supplied, token)

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Optional[Dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid content-length"})
                return None
            if length <= 0 or length > 256 * 1024:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "payload size out of range"})
                return None
            raw = self.rfile.read(length)
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid json"})
                return None
            if not isinstance(obj, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "json object required"})
                return None
            return obj

        def do_GET(self) -> None:
            if not self._client_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden"})
                return
            if self.path == "/v1/health":
                snap = bus.snapshot_state()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "providers": len(snap["providers"]),
                        "active_alert": snap["active_alert"] is not None,
                    },
                )
                return
            if self.path == "/v1/state":
                self._send_json(HTTPStatus.OK, bus.snapshot_state())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if not self._client_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden"})
                return
            if not self._token_ok():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return

            if self.path.startswith("/v1/push/"):
                pid = self.path[len("/v1/push/") :].strip("/")
                body = self._read_json()
                if body is None:
                    return
                fields = body.get("fields")
                if not isinstance(fields, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "fields object required"})
                    return
                ttl = body.get("ttl", 30)
                try:
                    n_keys, exp = bus.update_provider(pid, fields, float(ttl))
                except ValueError as e:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(e)})
                    return
                exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
                self._send_json(
                    HTTPStatus.OK, {"ok": True, "provider": pid, "keys": n_keys, "expires_at": exp_iso}
                )
                return

            if self.path == "/v1/alert":
                body = self._read_json()
                if body is None:
                    return
                try:
                    exp = bus.set_alert(
                        level=str(body.get("level", "info")),
                        source=str(body.get("source", "")),
                        text=str(body.get("text", "")),
                        ttl_sec=float(body.get("ttl", 60)),
                    )
                except ValueError as e:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(e)})
                    return
                exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
                self._send_json(HTTPStatus.OK, {"ok": True, "expires_at": exp_iso})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_DELETE(self) -> None:
            if not self._client_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden"})
                return
            if not self._token_ok():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return
            if self.path == "/v1/alert":
                bus.clear_alert()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    return BusHTTPHandler


def run_poll_provider(spec: Dict[str, Any], bus: SensorBus, stop_evt: threading.Event) -> None:
    pid = spec["id"]
    cmd = spec["command"]
    interval = max(1.0, float(spec.get("interval_sec", 5)))
    timeout = max(1.0, float(spec.get("timeout_sec", 5)))
    ttl = float(spec.get("ttl_sec", max(15.0, interval * 3)))
    log.info("Started poll provider %s (interval=%ss)", pid, interval)
    while not stop_evt.is_set():
        t0 = time.monotonic()
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            if res.returncode == 0 and res.stdout.strip():
                payload = json.loads(res.stdout)
                if isinstance(payload, dict) and isinstance(payload.get("fields"), dict):
                    bus.update_provider(pid, payload["fields"], ttl)
            else:
                log.warning("Poll provider %s failed (rc=%s): %s", pid, res.returncode, res.stderr.strip()[:200])
        except Exception as e:
            log.warning("Poll provider %s error: %s", pid, e)
        sleep_for = max(0.2, interval - (time.monotonic() - t0))
        stop_evt.wait(sleep_for)


def run_daemon_provider(spec: Dict[str, Any], bus: SensorBus, stop_evt: threading.Event) -> None:
    pid = spec["id"]
    cmd = spec["command"]
    ttl = float(spec.get("ttl_sec", 15))
    backoff = 1.0
    log.info("Started daemon provider %s: %s", pid, " ".join(cmd))
    while not stop_evt.is_set():
        proc: Optional[subprocess.Popen[str]] = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            assert proc.stdout is not None
            backoff = 1.0
            for line in proc.stdout:
                if stop_evt.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                    if isinstance(payload, dict) and isinstance(payload.get("fields"), dict):
                        bus.update_provider(pid, payload["fields"], ttl)
                except Exception as e:
                    log.warning("Daemon provider %s malformed line: %s", pid, e)
            rc = proc.wait(timeout=3)
            if not stop_evt.is_set():
                err = proc.stderr.read().strip()[:200] if proc.stderr else ""
                log.warning("Daemon provider %s exited (rc=%s): %s", pid, rc, err)
        except Exception as e:
            log.warning("Daemon provider %s crashed: %s", pid, e)
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if not stop_evt.is_set():
            stop_evt.wait(backoff)
            backoff = min(30.0, backoff * 2.0)


def load_providers(config_dir: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted(glob.glob(str(config_dir / "providers.d" / "*.json"))):
        try:
            data = json.loads(Path(p).read_text(encoding="utf-8"))
        except Exception as e:
            log.error("Invalid provider file %s: %s", p, e)
            continue
        if isinstance(data, dict) and "command" in data and data.get("enabled", True):
            out.append(data)
    return out


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gem12-busd", description="GEM12 Screen Bus Daemon")
    parser.add_argument("--config-dir", default="/etc/gem12")
    parser.add_argument("--run-dir", default="/run/gem12")
    args = parser.parse_args(argv)

    config_dir = Path(args.config_dir)
    run_dir = Path(args.run_dir)
    cfg_path = config_dir / "busd.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}

    bind_host = cfg.get("http_bind", "127.0.0.1")
    bind_port = int(cfg.get("http_port", 9180))
    allow_cidrs = cfg.get("allow_cidrs", ["127.0.0.0/8"])
    allow_nets = [ipaddress.ip_network(c, strict=False) for c in allow_cidrs]

    token: Optional[str] = None
    token_file = cfg.get("token_file")
    if token_file and Path(token_file).exists():
        token = Path(token_file).read_text(encoding="utf-8").strip() or None

    bus = SensorBus(run_dir=run_dir, compiled_dir=run_dir / "compiled")
    bus.clear_alert()  # Ensure _alert.txt exists initially

    stop_evt = threading.Event()
    threads: List[threading.Thread] = []

    for spec in load_providers(config_dir):
        mode = spec.get("mode", "poll")
        target = run_daemon_provider if mode == "daemon" else run_poll_provider
        th = threading.Thread(target=target, args=(spec, bus, stop_evt), daemon=True, name=f"prov-{spec['id']}")
        th.start()
        threads.append(th)

    def watchdog_loop() -> None:
        while not stop_evt.is_set():
            bus.tick_watchdog()
            stop_evt.wait(1.0)

    wd = threading.Thread(target=watchdog_loop, daemon=True, name="watchdog")
    wd.start()

    handler = make_handler(bus, allow_nets, token)
    server = ThreadingHTTPServer((bind_host, bind_port), handler)
    server.daemon_threads = True
    log.info("gem12-busd listening on %s:%d (allow=%s, auth=%s)", bind_host, bind_port, allow_cidrs, bool(token))

    def handle_sig(signum: int, _frame: Any) -> None:
        log.info("Signal %d received, shutting down...", signum)
        stop_evt.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop_evt.set()
        server.server_close()
        for th in threads:
            th.join(timeout=2.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
