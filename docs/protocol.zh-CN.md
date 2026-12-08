# GEM12 Screen Bus Protocol v1（通用副屏接入协议）

[English](protocol.md) | **简体中文**

> **定位**：面向天钡（AOOSTAR / Tianbei）GEM12 系列 960×376 内置副屏（USB `0416:90a1`）与 MAFP 指纹触控（`3274:8012`）的轻量级通用遥测总线与声明式 UI 协议，底层基于 [`asterctl`](https://github.com/expire5853/gem12-pve-display) / [`aoostar-rs`](https://github.com/zehnm/aoostar-rs)。
>
> **目标**：让局域网内任何主机或服务（Proxmox VE、NAS、LLM 推理、Home Assistant、软路由、下载器、脚本告警）只需写一份声明式 JSON 或发一行 HTTP POST 即可上屏展示，**无需编写驱动、修改渲染代码或手算像素坐标**。

---

## 1. 三层解耦架构

```mermaid
flowchart LR
    subgraph L3["L3 · 业务接入方（可无限扩展）"]
        P1["本地 Pull 插件<br/>/etc/gem12/providers.d/*.json<br/>(例: host, pve)"]
        P2["内网 Push 服务<br/>NAS / HA / LLM / 下载器<br/>POST :9180/v1/push/{id}"]
        P3["即时告警<br/>任意脚本 / Webhook<br/>POST :9180/v1/alert"]
    end

    subgraph L2["L2 · 通用总线与 UI 编译器（一次部署）"]
        BUS["gem12-busd<br/>调度 + HTTP 网关 + TTL 看护"]
        COMP["gem12-ctl sync<br/>声明式页面 → PNG 资产 + monitor.json"]
        PAGES["/etc/gem12/pages.d/*.json"]
    end

    subgraph L1["L1 · 硬件渲染层（永不改动）"]
        TMPFS["/run/gem12/sensors/*.txt (tmpfs)"]
        COMPILED["/run/gem12/compiled/ (monitor.json + PNG)"]
        ASTER["asterctl<br/>/dev/gem12-lcd + 3274:8012 触控"]
    end

    P1 --> BUS
    P2 --> BUS
    P3 --> BUS
    BUS -->|原子写入| TMPFS
    PAGES --> COMP -->|编译生成| COMPILED
    TMPFS -->|inotify 实时合并| ASTER
    COMPILED --> ASTER
```

---

## 2. 数据接入契约（Provider Telemetry）

每个数据源拥有唯一的 **`provider_id`**（匹配 `^[a-z0-9][a-z0-9-]{0,31}$`，如 `pve`、`nas`、`llm`、`ha`、`router`）。

### 2.1 命名空间与总线保留键

每个 provider 上报的扁平字典 `fields` 会自动加上 `<provider_id>_` 前缀并原子写入 `/run/gem12/sensors/<provider_id>.txt`（格式 `key: value\n`），由 `asterctl` 经 `inotify` 实时合并：

| 字段来源 | 最终 Sensor Key | 语义 |
|---|---|---|
| 业务上报 `{"cpu": "12.5%"}` | `<id>_cpu` | 自定义键值（自动清洗为单行 UTF-8 字符串） |
| 总线自动维护（在线） | `<id>_online_dot` = `●`，`<id>_offline_dot` = ``，`<id>_status` = `ONLINE` | 在 `ttl` 有效期内 |
| 总线自动维护（过期） | `<id>_online_dot` = ``，`<id>_offline_dot` = `○`，`<id>_status` = `STALE` | 超过 `ttl` 未上报时自动切换，字段置 `-` 防止展示僵尸假数据 |
| 总线自动维护 | `<id>_updated_at` = `HH:MM:SS` | 最近一次有效上报时间 |

> **隔离原则**：每个 provider 独占 `<provider_id>.txt`，互不干扰。

---

### 2.2 接入方式 A：本地 Pull 插件

在 `/etc/gem12/providers.d/<provider_id>.json` 放入声明文件，由 `gem12-busd` 自动调度：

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

- **`mode: "poll"`**（默认）：每 `interval_sec` 执行一次，stdout 输出一个 JSON 对象且退出码 `0`。
- **`mode: "daemon"`**：长驻子进程，每行输出一个 JSON 对象（NDJSON），消除进程反复拉起开销；异常退出自动指数退避重启。

标准 stdout 输出：

```json
{
  "fields": {
    "cpu_text": "12.5%",
    "cpu_pct": "12.5",
    "tctl_text": "58C",
    "ram_text": "16.0/64.0G"
  }
}
```

---

### 2.3 接入方式 B：内网 HTTP Push 网关

`gem12-busd` 提供轻量 HTTP/1.1 接口（默认绑定 `127.0.0.1:9180`，可配置为局域网 IP 并配合 CIDR 白名单；**严禁公网暴露**）。

#### ① 上报业务指标：`POST /v1/push/<provider_id>`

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

- `ttl`：超时秒数（默认 `30`，允许范围 `5..86400`），过期自动转 `STALE`。
- 返回：`200 OK` `{"ok": true, "provider": "llm", "keys": 5, "expires_at": "..."}`。

#### ② 推送全局即时告警：`POST /v1/alert`

无需预先注册页面，任意脚本均可把即时通知投送到**当前显示的任意页面底部专属告警带**：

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

- `level`：`info`（青蓝）/ `warn`（琥珀黄）/ `error`（珊瑚红），自动路由至互斥键 `_alert_info` / `_alert_warn` / `_alert_error`。
- 到期自动清除，或通过 `DELETE /v1/alert` 立即清除。

#### ③ 查询与探活接口

| 端点 | 用途 |
|---|---|
| `GET /v1/health` | 探活，返回 `{"ok": true, "providers": N, "active_alert": bool}` |
| `GET /v1/state` | 查看所有已注册 provider 状态（`ONLINE`/`STALE`）、剩余 TTL 及当前告警 |

#### 安全控制

- **CIDR 白名单**：在 `busd.json` 的 `allow_cidrs` 配置（默认 `["127.0.0.0/8"]`，可按需追加局域网段如 `192.0.2.0/24`），非白名单来源直接返回 `403 Forbidden`。
- **可选 Bearer Token**：在 `busd.json` 配置 `token_file`（权限 `0600`）后，所有 `POST`/`DELETE` 须带 `Authorization: Bearer <token>`。

---

## 3. UI 设计系统与声明式页面契约

针对 2.86 英寸 `960 × 376` 超宽屏（`2.55:1`，~360 PPI，40–80cm 观看距离），`gem12-ctl` 将**设计令牌 + 程序化 PNG 资产生成 + 免坐标版式编译**合为一体，确保后续任意新页面开箱即具备统一精致的仪表盘质感。

### 3.1 设计令牌与内置主题

| 令牌 | 默认主题 `obsidian-cyan` | 用途 |
|---|---|---|
| `canvas_bg` | `#070B12` | 深曜石黑画布，暗环境不刺眼，与黑色面板融为一体 |
| `card_bg` / `card_border` | `#101724` / `#1F2D42` | 圆角卡片底面 + `1px` 细描边 |
| `track_bg` | `#1B2638` | 进度条与圆弧仪表盘的暗色底槽 |
| `accent` | `#38BDF8` | 主强调色（标题、高亮数值、当前页码点） |
| `ok` / `warn` / `danger` | `#34D399` / `#FBBF24` / `#F87171` | 正常、警告、危险语义色 |
| `text_primary` / `text_muted` | `#F1F5F9` / `#7B8FA6` | 主数值白 / 弱化辅助标签 |
| `font_ui` / `font_num` | `DejaVuSans-Bold` / `DejaVuSansMono-Bold` | **动态数字强制等宽字体**，杜绝每秒刷新时左右抖动 |

在 `busd.json` 中切换 `"theme"` 后执行 `gem12-ctl sync` 即可全站一键换肤：
- `obsidian-cyan` — 深邃曜石青（默认）
- `amber-crt` — 复古工业琥珀
- `mono-contrast` — 极简纯黑高对比

### 3.2 动静分离渲染架构（零依赖程序化 PNG 资产）

`gem12-ctl` 内置纯 Python 标准库（`zlib` + `struct`）2× 超采样抗锯齿 PNG 渲染器，在 `compile`/`sync` 时自动生成资产至 `/run/gem12/compiled/img/`：

1. **每页静态底图 `bg_<page_id>.png`（`960×376`）**：固化圆角卡片、`1px` 描边、语义色条、分割线、进度条/圆环底槽及右下角页码点（`● ○`）；
2. **动态图形贴图**：自动生成 `accent`/`ok`/`warn`/`danger` 四色圆角渐变进度条（`asterctl` `mode: 3`）和 `240°` 顺时针圆弧贴图（`mode: 2`）；
3. **局部差分刷新**：`asterctl` 仅在底图上叠绘变化的文字、状态灯和裁切后的进度条/圆弧，并只通过串口传输变化的 47B 块。

### 3.3 五种标准 UI 组件（Widgets）

| `widget` | 视觉呈现 | 底层原语 | 适用场景 |
|---|---|---|---|
| `metric` | 圆角卡片 + 大号等宽主值 + 可选右上副指标与底注 | 底图卡片 + `mode: 1` 文本 | Load、网速、LLM tok/s、温湿度 |
| `bar` | 圆角卡片 + 主值/百分比 + 底部渐变胶囊进度条 | 底图底槽 + `mode: 3` Progress + `mode: 1` | CPU、RAM、ZFS/LVM 存储、VRAM |
| `ring` | `240°` 顺时针圆弧仪表盘 + 中心大号数值 + 底部标签 | 底图圆环轨道 + `mode: 2` Fan + `mode: 1` | 宿主机核心 Hero 仪表 |
| `row` | 水平圆角状态条：在线灯（`●`/`○`）+ 名称 + 双列数值 + 迷你进度条 | 底图行容器 + `mode: 1` 圆点 + `mode: 3` 迷你条 | VM/LXC 舰队、下载任务、服务状态 |
| `alert-bar` | 底部独立专属告警带（`y: 348..372`，与底栏物理零重叠） | 自动注入全部页面，无需业务声明 | 备份通知、高温告警、Webhook |

### 3.4 自动阈值变色

任意 `metric`、`bar`、`ring` 或 `row` 只需声明：

```json
"thresholds": { "warn": 70, "danger": 85 }
```

- `gem12-busd` 按 `value_key` 数值自动将结果路由到 `<key>__ok` / `<key>__warn` / `<key>__danger` 三个互斥键（未命中的图形数值槽置 `min`，文本槽置空）；
- `gem12-ctl` 自动在同一坐标叠放绿/琥珀/红三组槽位，实现零代码自动阈值变色。

### 3.5 六种免坐标版式（Layouts）

页面文件放在 `/etc/gem12/pages.d/*.json`（按文件名字典序轮播），共享统一顶栏（标题 + 副标题/状态灯 + 内置 `DATE_h_m_s_1` 时钟）、底栏（3 摘要槽 + 页码点）与底部专属告警带：

| `template` | 几何分配（`960×376`） | 推荐场景 |
|---|---|---|
| `hero-rings` | 左 2 个 `ring` 圆弧仪表 + 右 `2×2` 卡片网格 | 宿主机旗舰总览 |
| `grid-2x3` | `2 行 × 3 列` 卡片墙（混用 `bar`/`metric`） | NAS、LLM、Home Assistant 多维指标 |
| `list-4` | 4 行全宽状态条（`920×52`） | 重点 4 项大字监控 |
| `list-2col` | 高密度 `2 列 × 6 行`（最多 12 槽，每格 `454×35`） | VM/LXC 舰队、Docker 服务集群、多传感器矩阵 |
| `split-2col` | 左大卡/圆环（`320px`）+ 右 4 行详情（`586px`） | 单服务深度监控 |
| `raw-aster` | 直接透传原生 `asterctl` `sensor[]` 坐标数组 | 高级自定义逃生舱 |

### 3.6 声明式页面示例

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
      "value_key": "pve_gpu_temp_val", "min": 20, "max": 95,
      "thresholds": { "warn": 70, "danger": 85 }
    },
    { "widget": "metric", "title": "QUEUE", "key": "llm_queue", "color": "text_primary" },
    { "widget": "metric", "title": "BACKEND", "key": "llm_backend", "color": "ok" }
  ],
  "footer": [
    { "key": "llm_status" },
    { "key": "pve_load_line" },
    { "key": "pve_uptime_line" }
  ]
}
```

> 单个页面可自由跨 provider 混拼字段（例如在 `llm` 页直接展示宿主 `pve_gpu_temp`）。

---

## 4. 统一 CLI：`gem12-ctl`

| 命令 | 行为 |
|---|---|
| `gem12-ctl compile` | 校验 `/etc/gem12/pages.d/*.json`，生成 PNG 资产与 `/run/gem12/compiled/monitor.json` |
| `gem12-ctl sync` | 执行 `compile`，若有变更则自动重启 `gem12-display.service` 生效 |
| `gem12-ctl preview [out_dir]` | 通过 `asterctl --simulate --save` 离线渲染全部启用页面为 960×376 PNG（不碰串口） |
| `gem12-ctl status` | 查看服务状态、已接入 provider 列表、在线/过期状态与剩余 TTL |
| `gem12-ctl off` / `on` | 安全停止/恢复渲染服务并控制物理屏幕熄灭/点亮 |

---

## 5. 新业务快速接入示例（零驱动/零 UI 代码）

1. **接入 Home Assistant**：在 HA 配置每分钟触发的 `rest_command`，`POST /v1/push/ha` 上报温湿度/功耗，在 `/etc/gem12/pages.d/40-ha.json` 放一个 `grid-2x3` JSON，跑 `gem12-ctl preview && gem12-ctl sync`。
2. **接入 NAS / 下载器**：定时脚本一行 `curl` 推速率与任务数到 `/v1/push/nas`，放一个 `list-2col` 或 `grid-2x3` JSON，跑 `gem12-ctl sync`。
3. **接入一次性告警**：备份脚本或监控告警直接 `POST /v1/alert`，零配置立即上屏，到期自动消失。
