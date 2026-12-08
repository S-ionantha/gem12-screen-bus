#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Configurable Proxmox VE telemetry provider for GEM12 Screen Bus.

Streams NDJSON objects to stdout (daemon mode) or prints a single snapshot (--once).
High-frequency metrics (2s) read directly from /proc and /sys (<5ms, zero spawns).
Low-frequency metrics (10s) query ZFS, LVM-thin, mount points, and a single `pvesh` call.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def fmt_bytes_human(num: float, suffix: str = "G") -> str:
    if suffix == "T" or num >= 1024**4:
        return f"{num / (1024**4):.2f}T"
    if num >= 1024**3:
        return f"{num / (1024**3):.1f}G"
    if num >= 1024**2:
        return f"{num / (1024**2):.0f}M"
    return f"{num / 1024:.0f}K"


def fmt_rate(bps: float) -> str:
    if bps < 0:
        bps = 0.0
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f}M/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f}K/s"
    return f"{bps:.0f}B/s"


def fmt_uptime(seconds: float) -> str:
    sec = int(max(0.0, seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h"
    return f"{hours:02d}h {mins:02d}m"


class CpuSampler:
    def __init__(self) -> None:
        self._prev: Optional[Tuple[int, int]] = None

    def sample(self) -> float:
        line = ""
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                line = f.readline()
        except OSError:
            return 0.0
        parts = line.split()
        if len(parts) < 5 or parts[0] != "cpu":
            return 0.0
        vals = [int(x) for x in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        if self._prev is None:
            self._prev = (idle, total)
            return 0.0
        p_idle, p_total = self._prev
        self._prev = (idle, total)
        d_total = total - p_total
        d_idle = idle - p_idle
        if d_total <= 0:
            return 0.0
        return max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))


class NetRateSampler:
    def __init__(self, nic: str) -> None:
        self.nic = nic
        self._prev: Optional[Tuple[float, int, int]] = None

    def sample(self) -> Tuple[float, float]:
        if not self.nic:
            return (0.0, 0.0)
        rx_s = read_text(f"/sys/class/net/{self.nic}/statistics/rx_bytes")
        tx_s = read_text(f"/sys/class/net/{self.nic}/statistics/tx_bytes")
        if not rx_s or not tx_s:
            return (0.0, 0.0)
        now = time.monotonic()
        rx, tx = int(rx_s), int(tx_s)
        if self._prev is None:
            self._prev = (now, rx, tx)
            return (0.0, 0.0)
        pt, prx, ptx = self._prev
        self._prev = (now, rx, tx)
        dt = now - pt
        if dt <= 0.05:
            return (0.0, 0.0)
        return (max(0.0, (rx - prx) / dt), max(0.0, (tx - ptx) / dt))


def read_memory() -> Tuple[float, float, float]:
    info: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts:
                    info[k] = int(parts[0]) * 1024
    except OSError:
        return (0.0, 0.0, 0.0)
    total = float(info.get("MemTotal", 0))
    avail = float(info.get("MemAvailable", info.get("MemFree", 0)))
    used = max(0.0, total - avail)
    pct = (used / total * 100.0) if total > 0 else 0.0
    return (used, total, pct)


def read_hwmon() -> Dict[str, Optional[float]]:
    cpu_temp: Optional[float] = None
    gpu_temp: Optional[float] = None
    apu_watts: Optional[float] = None
    nvme_temps: List[float] = []
    ram_temps: List[float] = []

    for hdir in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_text(os.path.join(hdir, "name")).lower()
        if not name:
            continue
        if name in ("k10temp", "coretemp", "zenpower"):
            raw = read_text(os.path.join(hdir, "temp1_input"))
            if raw.lstrip("-").isdigit():
                cpu_temp = int(raw) / 1000.0
        elif name == "amdgpu":
            raw = read_text(os.path.join(hdir, "temp1_input"))
            if raw.lstrip("-").isdigit():
                gpu_temp = int(raw) / 1000.0
            for pfile in ("power1_average", "power1_input"):
                praw = read_text(os.path.join(hdir, pfile))
                if praw.isdigit():
                    apu_watts = int(praw) / 1_000_000.0
                    break
        elif name == "nvme":
            raw = read_text(os.path.join(hdir, "temp1_input"))
            if raw.lstrip("-").isdigit():
                nvme_temps.append(int(raw) / 1000.0)
        elif name.startswith("spd5118") or name == "jc42":
            raw = read_text(os.path.join(hdir, "temp1_input"))
            if raw.lstrip("-").isdigit():
                ram_temps.append(int(raw) / 1000.0)

    return {
        "cpu_temp": cpu_temp,
        "gpu_temp": gpu_temp,
        "apu_watts": apu_watts,
        "nvme_max": max(nvme_temps) if nvme_temps else None,
        "ram_max": max(ram_temps) if ram_temps else None,
    }


def detect_pve_version() -> str:
    try:
        res = subprocess.run(["pveversion"], capture_output=True, text=True, timeout=3, check=False)
        if res.returncode == 0 and res.stdout.strip():
            m = re.search(r"pve-manager/([0-9]+\.[0-9]+(?:\.[0-9]+)?)", res.stdout)
            if m:
                return f"PVE {m.group(1)}"
    except Exception:
        pass
    return "PVE"


def detect_bridge_cidr(bridge: str) -> str:
    if not bridge:
        return ""
    try:
        res = subprocess.run(
            ["ip", "-o", "-4", "addr", "show", "dev", bridge],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        m = re.search(r"inet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)", res.stdout)
        if m:
            return f"{bridge} {m.group(1)}"
    except Exception:
        pass
    return bridge


def read_storage_entry(spec: Dict[str, Any]) -> Tuple[str, str, float]:
    stype = spec.get("type", "mount")
    target = str(spec.get("target", "/"))
    try:
        if stype == "zfs":
            res = subprocess.run(
                ["zpool", "list", "-Hp", "-o", "alloc,size,cap", target],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = res.stdout.strip().split()
                if len(parts) >= 3:
                    used = float(parts[0])
                    total = float(parts[1])
                    pct = float(parts[2].rstrip("%"))
                    return (
                        f"{fmt_bytes_human(used)}/{fmt_bytes_human(total)}",
                        f"{pct:.0f}%",
                        pct,
                    )
        elif stype == "lvmthin":
            res = subprocess.run(
                ["lvs", "--noheadings", "--units", "b", "--nosuffix", "-o", "lv_size,data_percent", target],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = res.stdout.strip().split()
                if len(parts) >= 2:
                    total = float(parts[0])
                    pct = float(parts[1])
                    used = total * (pct / 100.0)
                    return (
                        f"{fmt_bytes_human(used)}/{fmt_bytes_human(total)}",
                        f"{pct:.0f}%",
                        pct,
                    )
        else:
            st = os.statvfs(target)
            total = float(st.f_blocks * st.f_frsize)
            free = float(st.f_bavail * st.f_frsize)
            used = max(0.0, total - free)
            pct = (used / total * 100.0) if total > 0 else 0.0
            return (
                f"{fmt_bytes_human(used)}/{fmt_bytes_human(total)}",
                f"{pct:.0f}%",
                pct,
            )
    except Exception:
        pass
    return ("N/A", "-", 0.0)


def fmt_gib_compact(num_bytes: float) -> str:
    g = num_bytes / (1024**3)
    if g >= 10.0 or abs(g - round(g)) < 0.05:
        return f"{g:.0f}"
    return f"{g:.1f}"


def read_guests(
    featured_vmids: List[int],
    max_guests: int = 12,
    name_aliases: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        res = subprocess.run(
            ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return out
        items = json.loads(res.stdout)
    except Exception:
        return out

    vms = [x for x in items if x.get("type") == "qemu"]
    lxcs = [x for x in items if x.get("type") == "lxc"]
    vm_run = sum(1 for x in vms if x.get("status") == "running")
    lxc_run = sum(1 for x in lxcs if x.get("status") == "running")
    out["guests_summary"] = f"VM {vm_run}/{len(vms)} · LXC {lxc_run}/{len(lxcs)}"

    by_id = {int(x["vmid"]): x for x in items if "vmid" in x}
    selected: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for vid in featured_vmids:
        if int(vid) in by_id and len(selected) < max_guests:
            selected.append(by_id[int(vid)])
            seen.add(int(vid))

    if len(selected) < max_guests:
        running_rest = [
            x for x in items if x.get("status") == "running" and int(x.get("vmid", -1)) not in seen
        ]
        running_rest.sort(key=lambda x: float(x.get("cpu", 0.0)), reverse=True)
        for x in running_rest:
            if len(selected) >= max_guests:
                break
            selected.append(x)
            seen.add(int(x["vmid"]))

    running_all = [x for x in items if x.get("status") == "running"]
    if running_all:
        top = max(running_all, key=lambda x: float(x.get("cpu", 0.0)))
        top_cpu = float(top.get("cpu", 0.0)) * 100.0
        out["top_guest"] = f"TOP {top.get('vmid')} {str(top.get('name', ''))[:12]} {top_cpu:.1f}%"
    else:
        out["top_guest"] = "TOP -"

    aliases = name_aliases or {}
    for idx in range(max_guests):
        if idx < len(selected):
            g = selected[idx]
            running = g.get("status") == "running"
            vid = g.get("vmid", "?")
            raw_name = aliases.get(str(vid), str(g.get("name", f"guest-{vid}")))
            name = raw_name[:11]
            cpu_pct = float(g.get("cpu", 0.0)) * 100.0 if running else 0.0
            mem_used = float(g.get("mem", 0.0)) if running else 0.0
            mem_max = float(g.get("maxmem", 0.0))
            mem_pct = (mem_used / mem_max * 100.0) if (running and mem_max > 0) else 0.0
            out[f"guest_{idx}_online"] = "●" if running else ""
            out[f"guest_{idx}_offline"] = "" if running else "○"
            out[f"guest_{idx}_name"] = f"{vid} {name}"
            out[f"guest_{idx}_cpu"] = f"{cpu_pct:4.1f}%"
            out[f"guest_{idx}_mem"] = f"{mem_used / (1024**3):.1f}/{fmt_gib_compact(mem_max)}G"
            out[f"guest_{idx}_mem_pct"] = f"{mem_pct:.1f}"
        else:
            out[f"guest_{idx}_online"] = ""
            out[f"guest_{idx}_offline"] = "○"
            out[f"guest_{idx}_name"] = "-"
            out[f"guest_{idx}_cpu"] = " 0.0%"
            out[f"guest_{idx}_mem"] = "0.0/0G"
            out[f"guest_{idx}_mem_pct"] = "0"

    return out


def default_config() -> Dict[str, Any]:
    return {
        "primary_bridge": "vmbr0",
        "nics": [],
        "throughput_nic": "",
        "storages": [
            {"key": "storage0", "type": "mount", "target": "/"},
        ],
        "featured_vmids": [],
        "interval_sec": 2,
        "slow_interval_sec": 10,
    }


def auto_detect_nics(cfg: Dict[str, Any]) -> Tuple[List[str], str]:
    nics = list(cfg.get("nics") or [])
    if not nics:
        for path in sorted(glob.glob("/sys/class/net/*")):
            iface = os.path.basename(path)
            if iface == "lo" or iface.startswith(("veth", "fwbr", "fwpr", "fwln", "tap", "docker", "br-", "vmbr")):
                continue
            nics.append(iface)
            if len(nics) >= 3:
                break
    tp_nic = str(cfg.get("throughput_nic") or "")
    if not tp_nic:
        for iface in nics:
            if read_text(f"/sys/class/net/{iface}/operstate") == "up":
                tp_nic = iface
                break
        if not tp_nic and nics:
            tp_nic = nics[0]
    return nics, tp_nic


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configurable Proxmox VE telemetry provider")
    parser.add_argument("--config", help="Path to provider JSON configuration file")
    parser.add_argument("--once", action="store_true", help="Emit one snapshot and exit")
    args = parser.parse_args(argv)

    cfg = default_config()
    if args.config and Path(args.config).exists():
        user_cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        cfg.update(user_cfg)

    interval = max(1.0, float(cfg.get("interval_sec", 2)))
    slow_interval = max(5.0, float(cfg.get("slow_interval_sec", 10)))
    bridge = str(cfg.get("primary_bridge", "vmbr0"))
    nics, tp_nic = auto_detect_nics(cfg)
    storages = list(cfg.get("storages") or [])
    featured_vmids = [int(x) for x in (cfg.get("featured_vmids") or [])]
    name_aliases = {str(k): str(v) for k, v in (cfg.get("name_aliases") or {}).items()}

    pve_ver = detect_pve_version()
    hostname = socket.gethostname()
    cpu_sampler = CpuSampler()
    net_sampler = NetRateSampler(tp_nic)
    # Prime samplers briefly for --once accuracy
    cpu_sampler.sample()
    net_sampler.sample()
    if args.once:
        time.sleep(0.3)

    slow_cache: Dict[str, str] = {}
    last_slow = 0.0

    while True:
        t0 = time.monotonic()
        fields: Dict[str, str] = {}

        # High-frequency /proc & /sys metrics
        cpu_pct = cpu_sampler.sample()
        mem_used, mem_total, mem_pct = read_memory()
        hw = read_hwmon()
        rx_bps, tx_bps = net_sampler.sample()

        load_parts = read_text("/proc/loadavg").split()
        load1 = load_parts[0] if load_parts else "0.00"
        up_parts = read_text("/proc/uptime").split()
        up_sec = float(up_parts[0]) if up_parts else 0.0

        fields["node"] = hostname
        fields["version"] = pve_ver
        fields["cpu_pct"] = f"{cpu_pct:.1f}"
        fields["cpu_text"] = f"{cpu_pct:.1f}%"
        fields["ram_pct"] = f"{mem_pct:.1f}"
        fields["ram_text"] = f"{mem_pct:.0f}%"
        fields["ram_sub"] = f"{mem_used / (1024**3):.1f}/{mem_total / (1024**3):.0f}G"

        tctl = hw["cpu_temp"]
        gpu_t = hw["gpu_temp"]
        watts = hw["apu_watts"]
        nvme_t = hw["nvme_max"]
        fields["tctl_val"] = f"{tctl:.1f}" if tctl is not None else "0"
        fields["tctl_text"] = f"{tctl:.0f}C" if tctl is not None else "N/A"
        fields["gpu_temp_val"] = f"{gpu_t:.1f}" if gpu_t is not None else "0"
        fields["gpu_temp_text"] = f"GPU {gpu_t:.0f}C" if gpu_t is not None else "GPU N/A"
        fields["apu_watts"] = f"{watts:.1f}W" if watts is not None else "-"
        fields["nvme_temp_val"] = f"{nvme_t:.1f}" if nvme_t is not None else "0"
        fields["nvme_temp_text"] = f"NVMe {nvme_t:.0f}C" if nvme_t is not None else "NVMe N/A"
        fields["thermal_main"] = (
            f"{gpu_t:.0f}C / {nvme_t:.0f}C"
            if (gpu_t is not None and nvme_t is not None)
            else (f"{tctl:.0f}C" if tctl is not None else "N/A")
        )
        fields["thermal_caption"] = "GPU / NVMe"

        fields["net_rx_tx"] = f"D {fmt_rate(rx_bps)}"
        fields["net_tx_sub"] = f"U {fmt_rate(tx_bps)}"
        fields["net_caption"] = f"NIC {tp_nic or '-'}"

        # NIC link states
        bridge_up = read_text(f"/sys/class/net/{bridge}/operstate") == "up"
        fields["bridge_online"] = "●" if bridge_up else ""
        fields["bridge_offline"] = "" if bridge_up else "○"
        for idx, nic in enumerate(nics[:3]):
            up = read_text(f"/sys/class/net/{nic}/operstate") == "up"
            fields[f"nic{idx}_online"] = "●" if up else ""
            fields[f"nic{idx}_offline"] = "" if up else "○"
            fields[f"nic{idx}_label"] = nic

        fields["load_line"] = f"LOAD {load1}"
        fields["uptime_line"] = f"UP {fmt_uptime(up_sec)}"

        # Low-frequency storage, bridge IP & guest queries
        if (t0 - last_slow) >= slow_interval or not slow_cache:
            slow_cache["bridge_label"] = detect_bridge_cidr(bridge)
            for idx, st_spec in enumerate(storages[:3]):
                skey = str(st_spec.get("key") or f"storage{idx}")
                text, pct_text, pct_val = read_storage_entry(st_spec)
                slow_cache[f"{skey}_text"] = text
                slow_cache[f"{skey}_sub"] = pct_text
                slow_cache[f"{skey}_pct"] = f"{pct_val:.1f}"
            guest_data = read_guests(featured_vmids, name_aliases=name_aliases)
            if guest_data:
                slow_cache.update(guest_data)
            last_slow = t0

        fields.update(slow_cache)

        sys.stdout.write(json.dumps({"fields": fields}, ensure_ascii=False) + "\n")
        sys.stdout.flush()

        if args.once:
            break
        elapsed = time.monotonic() - t0
        time.sleep(max(0.2, interval - elapsed))

    return 0


if __name__ == "__main__":
    sys.exit(main())
