# GEM12 Screen Bus Protocol v1

**English** | [简体中文](protocol.zh-CN.md)

> **Overview**: A lightweight, hardware-agnostic telemetry bus and declarative UI protocol for the 960×376 built-in auxiliary LCD (USB `0416:90a1`) and MAFP touch sensor (USB `3274:8012`) on AOOSTAR / Tianbei GEM12 series mini PCs. Built on top of [`asterctl`](https://github.com/expire5853/gem12-pve-display) / [`aoostar-rs`](https://github.com/zehnm/aoostar-rs).
>
> **Goal**: Integrate any host or LAN service (Proxmox VE, NAS, LLM inference server, Home Assistant, router, downloader, cron alerts) via declarative JSON or a single HTTP POST—without writing display drivers, editing renderer code, or manually calculating pixel coordinates.

---

## 1. Three-Layer Architecture

```mermaid
flowchart LR
    subgraph L3["L3 · Providers & Integrations (Extensible)"]
        P1["Local Pull Providers<br/>/etc/gem12/providers.d/*.json<br/>(e.g., host, pve)"]
        P2["LAN Push Services<br/>NAS / HA / LLM / Downloader<br/>POST :9180/v1/push/{id}"]
        P3["Ephemeral Alerts<br/>Scripts / Webhooks<br/>POST :9180/v1/alert"]
    end

    subgraph L2["L2 · Screen Bus & UI Compiler (Deploy Once)"]
        BUS["gem12-busd<br/>Scheduler + HTTP Ingress + TTL Watchdog"]
        COMP["gem12-ctl sync<br/>Declarative Pages → Assets + monitor.json"]
        PAGES["/etc/gem12/pages.d/*.json"]
    end

    subgraph L1["L1 · Hardware Renderer (Unchanged)"]
        TMPFS["/run/gem12/sensors/*.txt (tmpfs)"]
        COMPILED["/run/gem12/compiled/ (monitor.json + PNGs)"]
        ASTER["asterctl<br/>/dev/gem12-lcd + 3274:8012 Touch"]
    end

    P1 --> BUS
    P2 --> BUS
    P3 --> BUS
    BUS -->|atomic write| TMPFS
    PAGES --> COMP -->|generate| COMPILED
    TMPFS -->|inotify merge| ASTER
    COMPILED --> ASTER
```

---

## 2. Data Ingestion Protocol (Provider Telemetry)

Every telemetry source owns a **`provider_id`** matching `^[a-z0-9][a-z0-9-]{0,31}$` (e.g., `pve`, `nas`, `llm`, `ha`, `router`).

### 2.1 Namespace & Reserved Keys

Each provider's flat `fields` dictionary is prefixed with `<provider_id>_` and atomically written to `/run/gem12/sensors/<provider_id>.txt` (`key: value\n`), which `asterctl` merges in real time via `inotify`:

| Source | Final Sensor Key | Semantics |
|---|---|---|
| Provider payload `{"cpu": "12.5%"}` | `<id>_cpu` | Custom key/value (sanitized to single-line UTF-8 string) |
| Bus auto-managed (active) | `<id>_online_dot` = `●`, `<id>_offline_dot` = ``, `<id>_status` = `ONLINE` | Active while within `ttl` |
| Bus auto-managed (expired) | `<id>_online_dot` = ``, `<id>_offline_dot` = `○`, `<id>_status` = `STALE` | Automatically flipped when `ttl` expires to prevent stale/zombie metrics |
| Bus auto-managed | `<id>_updated_at` = `HH:MM:SS` | Last valid update timestamp |

> **Isolation rule**: Each provider writes exclusively to its own `<provider_id>.txt` file.

---

### 2.2 Mode A: Local Pull Providers

Drop a JSON descriptor into `/etc/gem12/providers.d/<provider_id>.json`:

```json
{
  "id": "pve",
  "enabled": true,
  "mode": "daemon",
  "command": ["/usr/bin/python3", "/opt/gem12/providers/pve_host.py", "--config", "/etc/gem12/providers.d/pve-config.json"],
  "interval_sec": 2,
  "timeout_sec": 5,
  "ttl_sec": 15
}
```

- **`mode: "poll"`** (default): Executed every `interval_sec`; stdout prints one JSON object and exits `0`.
- **`mode: "daemon"`**: Long-running child process streaming one JSON object per line (NDJSON), eliminating process-spawn overhead; automatically restarted with exponential backoff on exit.

Standard stdout payload:

```json
{
  "fields": {
    "cpu_text": "12.5%",
    "cpu_pct": "12.5",
    "tctl_text": "58.2C",
    "ram_text": "16.0/64.0G"
  }
}
```

---

### 2.3 Mode B: LAN HTTP Push Gateway

`gem12-busd` exposes a minimal HTTP/1.1 API on a configured LAN interface (default `127.0.0.1:9180`; configurable to a LAN IP with CIDR allowlist; **never expose directly to the public internet**).

#### ① Push Telemetry: `POST /v1/push/<provider_id>`

```bash
curl -sS -X POST http://192.0.2.10:9180/v1/push/llm \
  -H 'Content-Type: application/json' \
  -d '{
    "ttl": 60,
    "fields": {
      "model": "llama-3-8b",
      "tps": "32.4 tok/s",
      "vram_text": "12.4/24.0G",
      "vram_pct": "51.7",
      "queue": "0"
    }
  }'
```

- `ttl`: seconds before marking `STALE` (default `30`, clamped to `5..86400`).
- Response: `200 OK` `{"ok": true, "provider": "llm", "keys": 5, "expires_at": "..."}`.

#### ② Push Global Alert Banner: `POST /v1/alert`

Any host or script can surface an immediate banner across whichever page is currently displayed without registering a page:

```bash
curl -sS -X POST http://192.0.2.10:9180/v1/alert \
  -H 'Content-Type: application/json' \
  -d '{
    "level": "warn",
    "source": "BACKUP",
    "text": "Nightly backup finished (12.4 GiB)",
    "ttl": 120
  }'
```

- `level`: `info` | `warn` | `error` — routed to mutually exclusive keys `_alert_info`, `_alert_warn`, `_alert_error` for semantic coloring.
- Automatically cleared after `ttl`, or immediately via `DELETE /v1/alert`.

#### ③ Inspection Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /v1/health` | Liveness probe returning `{"ok": true, "providers": N, "active_alert": bool}` |
| `GET /v1/state` | Inspect all registered providers, `ONLINE`/`STALE` state, remaining TTL, and latest values |

#### Security Controls

- **CIDR Allowlist**: Configured via `allow_cidrs` in `busd.json` (default `["127.0.0.0/8"]`, extendable to private LAN subnets such as `192.0.2.0/24`). Requests outside the allowlist receive `403 Forbidden`.
- **Optional Bearer Token**: When `token_file` (mode `0600`) is configured in `busd.json`, all `POST`/`DELETE` requests must include `Authorization: Bearer <token>`.

---

## 3. UI Design System & Declarative Page Schema

To avoid hand-calculating pixel coordinates while keeping every new page visually cohesive and glanceable from 40–80 cm on the 2.86" `960 × 376` (~360 PPI) display, `gem12-ctl` pairs a design token system with procedural PNG asset generation.

### 3.1 Design Tokens & Built-in Themes

| Token | Default (`obsidian-cyan`) | Purpose |
|---|---|---|
| `canvas_bg` | `#070B12` | Deep obsidian background blending with the black bezel |
| `card_bg` / `card_border` | `#101724` / `#1F2D42` | Rounded `12px` card surface + `1px` border (`20px` outer margin, `14px` gap) |
| `track_bg` | `#1B2638` | Dark trough for progress bars and circular gauges |
| `accent` | `#38BDF8` | Primary brand highlight, page title, active page dot |
| `ok` / `warn` / `danger` | `#34D399` / `#FBBF24` / `#F87171` | Semantic state colors |
| `text_primary` / `text_muted` | `#F1F5F9` / `#7B8FA6` | High-contrast metric values vs. subdued labels |
| `font_ui` / `font_num` | `DejaVuSans-Bold` / `DejaVuSansMono-Bold` | **Monospace enforced for dynamic numbers** to eliminate horizontal jitter |

Built-in themes selectable via `"theme"` in `busd.json`:
- `obsidian-cyan` — Deep dark blue-black with cyan/emerald accents (default)
- `amber-crt` — Industrial charcoal with warm amber instrumentation tones
- `mono-contrast` — Minimalist pure-black & crisp white high-contrast mode

### 3.2 Static/Dynamic Split Rendering (Zero-Dependency Procedural Assets)

`gem12-ctl` includes a pure Python standard-library (`zlib` + `struct`) 2× supersampled anti-aliased PNG generator (no Pillow/ImageMagick dependency). On `gem12-ctl compile`/`sync`, it writes to `/run/gem12/compiled/img/`:

1. **Per-page static backdrop `bg_<page_id>.png` (`960×376`)**: Pre-renders rounded cards, `1px` borders, accent bars, header/footer dividers, gauge/bar tracks, and the page indicator dots (`● ○`);
2. **Dynamic graphic sprites**: Generates rounded gradient progress bar sprites (`asterctl` `mode: 3`) and clockwise circular arc sprites (`asterctl` `mode: 2`, `direction: 1`) in `accent`/`ok`/`warn`/`danger` variants;
3. **Differential foreground updates**: `asterctl` alpha-blends only changing text, status dots, and cropped bars/rings over the backdrop and transmits only changed 47-byte RGB565 chunks over USB serial.

### 3.3 Standard Widgets

| `widget` | Visual Component | Underlying Primitive | Best For |
|---|---|---|---|
| `metric` | Rounded card with hero monospace value (`34–40px`), optional top-right sub-metric, bottom caption | Backdrop card + `mode: 1` Text | Load, throughput, tok/s, temperature |
| `bar` | Rounded card with value/percent + `8px` rounded gradient progress bar | Backdrop track + `mode: 3` Progress + `mode: 1` | CPU, RAM, ZFS/LVM storage, VRAM |
| `ring` | `240°` clockwise circular arc gauge + centered hero readout + label | Backdrop ring track + `mode: 2` Fan + `mode: 1` | Primary hero telemetry (CPU/RAM) |
| `row` | Full-width status bar: online/offline dot (`●`/`○`) + label + 2 numeric columns + mini bar | Backdrop row + `mode: 1` dots + `mode: 3` bar | VMs/LXCs, downloads, services |
| `alert-bar` | Footer overlay banner (`info`/`warn`/`error`) | Auto-injected across all pages | Backups, high temp, disk full, webhooks |

### 3.4 Automatic Threshold Coloring

Any `metric`, `bar`, or `ring` widget can declare numeric thresholds:

```json
"thresholds": { "warn": 70, "danger": 85 }
```

- `gem12-busd` evaluates `value_key` and routes the formatted text/numeric value into mutually exclusive keys `<key>__ok`, `<key>__warn`, or `<key>__danger` (leaving the other two empty);
- `gem12-ctl` emits stacked `asterctl` slots at the same coordinates using `ok` / `warn` / `danger` colors and sprites—giving automatic semantic color shifts with zero provider code.

### 3.5 Built-in Coordinate-Free Layouts

Pages live in `/etc/gem12/pages.d/*.json` (sorted lexicographically) and share a consistent frame (header `y: 12..62` with title, subtitle/status dots, and built-in `DATE_h_m_s_1` clock; body `y: 72..320`; footer `y: 330..364` with 3 summary slots, page dots, and alert overlay):

| `template` | Geometry (`960×376`) | Recommended Use |
|---|---|---|
| `hero-rings` | Left 2× `ring` gauges (`170×170`) + right `2×2` card grid (`bar`/`metric`) | Primary host overview |
| `grid-2x3` | `2 × 3` uniform card wall (`298×116` each, mixing `bar`/`metric`) | NAS, LLM, Home Assistant, sensors |
| `list-4` | 4 full-width status rows (`920×52` each) with online dots & mini bars | Featured VMs/containers, active downloads |
| `list-2col` | High-density `2 × 6` grid (up to 12 items, `454×35` each) with online dots, 2 numeric columns & mini bars | Full cluster VM/LXC fleet, Docker stacks, multi-sensor matrix |
| `split-2col` | Left hero card/ring (`320px`) + right 4 compact key-value rows (`586px`) | Single-service deep dive |
| `raw-aster` | Pass-through native `asterctl` `sensor[]` array & custom image | Escape hatch for custom artwork |

### 3.6 Declarative Page Example

```json
{
  "id": "llm-status",
  "enabled": true,
  "title": "LLM · Inference",
  "provider": "llm",
  "subtitle_key": "llm_endpoint",
  "template": "grid-2x3",
  "cards": [
    { "widget": "metric", "title": "MODEL", "key": "llm_model", "color": "accent" },
    { "widget": "metric", "title": "SPEED", "key": "llm_tps", "color": "ok" },
    {
      "widget": "bar", "title": "VRAM", "key": "llm_vram_text",
      "value_key": "llm_vram_pct", "min": 0, "max": 100,
      "thresholds": { "warn": 75, "danger": 90 }
    },
    {
      "widget": "bar", "title": "GPU TEMP", "key": "pve_gpu_temp_text",
      "value_key": "pve_gpu_temp", "min": 20, "max": 95,
      "thresholds": { "warn": 70, "danger": 85 }
    },
    { "widget": "metric", "title": "QUEUE", "key": "llm_queue", "color": "text_primary" },
    { "widget": "metric", "title": "BACKEND", "key": "llm_backend", "color": "ok" }
  ],
  "footer": [
    { "key": "llm_status_line" },
    { "key": "pve_load_line" },
    { "key": "pve_uptime_line" }
  ]
}
```

> Widgets may freely combine keys from multiple providers (e.g., referencing host `pve_gpu_temp` on the `llm` page).

---

## 4. Management CLI (`gem12-ctl`)

| Command | Action |
|---|---|
| `gem12-ctl compile` | Validate `/etc/gem12/pages.d/*.json`, generate PNG assets and `/run/gem12/compiled/monitor.json` |
| `gem12-ctl sync` | Run `compile` and restart `gem12-display.service` if compiled output changed |
| `gem12-ctl preview [out_dir]` | Render all enabled pages offline via `asterctl --simulate --save` into `960×376` PNGs (no serial access) |
| `gem12-ctl status` | Show systemd service health, registered providers, online/stale status, and active page count |
| `gem12-ctl off` / `on` | Safely stop/start renderer and switch physical LCD off/on without serial port contention |

---

## 5. Adding New Integrations (Zero Driver/UI Code)

1. **Home Assistant**: Add a `rest_command` posting `{"ttl":180,"fields":{"temp":"24.5C","hum":"52%","power":"185W"}}` to `/v1/push/ha`, drop a `grid-2x3` JSON into `/etc/gem12/pages.d/40-ha.json`, run `gem12-ctl preview && gem12-ctl sync`.
2. **NAS / Downloader**: Push transfer rates & queue depth to `/v1/push/nas` via cron/webhook, drop a `list-4` or `grid-2x3` page JSON, run `gem12-ctl sync`.
3. **One-off Alerts**: `POST /v1/alert` directly from any backup script or monitor—zero page registration required.
