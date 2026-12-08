# gem12-screen-bus

**English** | [简体中文](README.zh-CN.md)

A zero-dependency telemetry bus and declarative UI compiler for the built-in 2.86" `960×376` auxiliary LCD (`0416:90a1`) and MAFP touch sensor (`3274:8012`) on **AOOSTAR / Tianbei GEM12** series mini PCs.

Built on top of [`asterctl`](https://github.com/expire5853/gem12-pve-display) / [`aoostar-rs`](https://github.com/zehnm/aoostar-rs).

## Preview

> Rendered with synthetic example data (`192.0.2.10/24`) via `gem12-ctl preview`.

![Host overview with dual ring gauges and threshold progress bars](docs/img/preview-overview.png)

![High-density 12-slot dual-column fleet view with alert banner](docs/img/preview-fleet.png)

## Why gem12-screen-bus?

Instead of hardcoding host metrics and hand-calculating pixel coordinates for every dashboard, `gem12-screen-bus` separates the display stack into three layers:

1. **Hardware Renderer (`asterctl`)**: Owns `/dev/gem12-lcd` and `3274:8012` touch gestures (tap to wake, double-tap to switch pages, hold 2s to sleep) with differential RGB565 refreshes.
2. **Screen Bus & UI Compiler (`gem12-busd` + `gem12-ctl`)**:
   - Pure Python 3.11+ standard library (zero `pip` dependencies, zero Pillow/ImageMagick required).
   - **Pull & Push ingestion**: Schedules local `poll`/`daemon` plugins and exposes a LAN-only HTTP API (`POST /v1/push/<provider>`, `POST /v1/alert`) with CIDR allowlist and optional Bearer token auth.
   - **Anti-stale TTL watchdog**: Automatically flips expired providers to `STALE` and clears expired alert banners.
   - **Coordinate-free UI system**: Procedural 2× supersampled anti-aliased PNG backdrop, gradient progress bar, and circular arc gauge generator with 3 built-in themes (`obsidian-cyan`, `amber-crt`, `mono-contrast`), 6 layouts (`hero-rings`, `grid-2x3`, `list-4`, `list-2col`, `split-2col`, `raw-aster`), and automatic threshold coloring.
   - **Zero SSD wear**: All runtime state, compiled assets, and sensor files live in `tmpfs` (`/run/gem12/`).
3. **Pluggable Providers & Pages**: Add Proxmox VE, NAS, Home Assistant, LLM inference, or one-off backup alerts via a ~25-line JSON file or a single `curl` command.

See [docs/protocol.md](docs/protocol.md) for the complete **GEM12 Screen Bus Protocol v1** specification.

## Quick Start (Linux / Proxmox VE Host)

1. Download a release of [`asterctl`](https://github.com/expire5853/gem12-pve-display/releases) and place the binary at `/opt/gem12/bin/asterctl`.
2. Install `gem12-screen-bus`:
   ```bash
   sudo ./scripts/install.sh
   ```
3. Copy and edit configurations from `examples/` into `/etc/gem12/`:
   - `/etc/gem12/busd.json`
   - `/etc/gem12/providers.d/pve.json` & `pve-config.json`
   - `/etc/gem12/pages.d/10-pve-overview.json` & `20-pve-guests.json`
4. Verify rendered pages offline before touching the physical display:
   ```bash
   sudo systemctl start gem12-busd.service
   sudo /opt/gem12/bin/gem12-ctl preview /tmp/gem12-preview
   ```
5. Enable services:
   ```bash
   sudo systemctl enable --now gem12-busd.service gem12-display.service
   ```

## Pushing Data or Alerts from Any LAN Host

```bash
# Push custom provider telemetry
curl -sS -X POST http://192.0.2.10:9180/v1/push/llm \
  -H 'Content-Type: application/json' \
  -d '{"ttl": 60, "fields": {"model": "llama-3-8b", "tps": "32.4 tok/s"}}'

# Display an immediate alert banner on any active page
curl -sS -X POST http://192.0.2.10:9180/v1/alert \
  -H 'Content-Type: application/json' \
  -d '{"level": "warn", "source": "BACKUP", "text": "Backup completed", "ttl": 120}'
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## Disclaimer & Safety

The underlying display protocol used by `asterctl` is community reverse-engineered without official vendor documentation. Always preview layouts with `gem12-ctl preview` before enabling live output, never run two processes against `/dev/gem12-lcd` simultaneously, and do not run `fprintd` alongside MAFP touch mode.

## License

Dual-licensed under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), matching upstream `aoostar-rs` / `gem12-pve-display`.
