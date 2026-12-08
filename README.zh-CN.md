# gem12-screen-bus

[English](README.md) | **简体中文**

面向 **天钡（AOOSTAR / Tianbei）GEM12** 系列迷你主机内置 2.86 英寸 `960×376` 副屏（USB `0416:90a1`）与 MAFP 指纹触控模块（`3274:8012`）的**零依赖通用状态总线与声明式 UI 编译器**。

底层渲染驱动基于 [`asterctl`](https://github.com/expire5853/gem12-pve-display) / [`aoostar-rs`](https://github.com/zehnm/aoostar-rs)。

## 效果预览

> 以下图片均使用脱敏模拟数据（`192.0.2.10/24`）经 `gem12-ctl preview` 离线渲染生成。

![宿主机总览页：双圆弧仪表盘与阈值变色进度条](docs/img/preview-overview.png)

![高密度 12 槽双列舰队监控页与全局告警横幅](docs/img/preview-fleet.png)

## 为什么做 gem12-screen-bus？

如果每接一个新服务（PVE、NAS、LLM、Home Assistant、下载器）都要改写采集程序、手算 960×376 像素坐标、重新切底图，维护成本极高。`gem12-screen-bus` 将副屏拆分为三层彻底解耦的架构：

1. **硬件渲染层（`asterctl`）**：独占 `/dev/gem12-lcd` 串口与 `3274:8012` 触控手势（息屏轻触唤醒、双击切页、长按 2 秒熄屏），只推送变化的 47 字节 RGB565 差分块。
2. **通用总线与 UI 编译器（`gem12-busd` + `gem12-ctl`）**：
   - **零第三方依赖**：纯 Python 3.11+ 标准库编写，不需要 `pip`、不需要 Pillow / ImageMagick。
   - **Pull + Push 双模接入**：既支持本地 `poll` / `daemon`（NDJSON）采集插件，也内置纯内网 HTTP 入口（`POST /v1/push/<provider>` 与 `POST /v1/alert`），支持 CIDR 来源白名单与可选 Bearer Token 鉴权。
   - **TTL 防僵尸看护**：超时未上报的接入方自动标为 `STALE`、离线灰灯，过期告警横幅自动清空。
   - **免像素坐标 UI 系统**：内置 2× 超采样抗锯齿 PNG 资产生成器，自动生成每页专属圆角卡片底图、渐变胶囊进度条与 `240°` 顺时针圆弧贴图；内置 3 套主题（`obsidian-cyan`、`amber-crt`、`mono-contrast`）、6 种版式（`hero-rings`、`grid-2x3`、`list-4`、`list-2col`、`split-2col`、`raw-aster`）以及**自动阈值变色**。
   - **零 SSD 写入损耗**：全部运行期传感器文件与编译产物均落在内存盘 `tmpfs`（`/run/gem12/`）。
3. **可插拔业务接入**：后续接入 NAS、LLM、Home Assistant、qBittorrent 或任意脚本告警，只需放一份约 25 行的声明式 JSON 或发一行 `curl`，无需再动驱动和渲染代码。

完整协议规范见 **[docs/protocol.zh-CN.md](docs/protocol.zh-CN.md)**。

## 快速上手（Linux / Proxmox VE 宿主机）

1. 从 [`gem12-pve-display` Releases](https://github.com/expire5853/gem12-pve-display/releases) 下载 Linux x64 版 `asterctl` 二进制，放到 `/opt/gem12/bin/asterctl`（`chmod +x`）。
2. 安装 `gem12-screen-bus`：
   ```bash
   sudo ./scripts/install.sh
   ```
3. 从 `examples/` 复制并按你的环境修改配置到 `/etc/gem12/`：
   - `/etc/gem12/busd.json`（监听地址、内网白名单、主题、轮播间隔）
   - `/etc/gem12/providers.d/pve.json` 与 `pve-config.json`（网卡、存储池、重点关注 VM/LXC 与简称映射）
   - `/etc/gem12/pages.d/10-pve-overview.json` 与 `20-pve-fleet.json`
4. **先离线出图验收，再点亮物理屏幕**：
   ```bash
   sudo systemctl start gem12-busd.service
   sudo /opt/gem12/bin/gem12-ctl preview /tmp/gem12-preview
   ```
5. 检查预览 PNG 无误后，启用开机自启服务：
   ```bash
   sudo systemctl enable --now gem12-busd.service gem12-display.service
   ```

## 从任意内网设备推送数据或告警

```bash
# 推送自定义业务指标（配合 pages.d 中声明的页面即可上屏）
curl -sS -X POST http://192.0.2.10:9180/v1/push/llm \
  -H 'Content-Type: application/json' \
  -d '{"ttl": 60, "fields": {"model": "llama-3-8b", "tps": "32.4 tok/s"}}'

# 零配置推送全局即时告警横幅（显示在当前任意页面底部，到期自动消失）
curl -sS -X POST http://192.0.2.10:9180/v1/alert \
  -H 'Content-Type: application/json' \
  -d '{"level": "warn", "source": "BACKUP", "text": "Backup completed", "ttl": 120}'
```

## 日常运维命令

```bash
gem12-ctl status                   # 查看服务状态与已接入 provider 剩余 TTL
gem12-ctl preview /tmp/preview     # 离线渲染所有页面为 960x376 PNG
gem12-ctl sync                     # 重新编译页面/主题并平滑重启显示服务
gem12-ctl off                      # 安全息屏（自动先停渲染服务避免串口冲突）
gem12-ctl on                       # 亮屏并恢复渲染服务
```

## 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```

## 安全与风险提示

- 底层屏幕通信协议来自社区对 `AOOSTAR-X` 的逆向分析，没有厂商官方文档。建议每次修改布局后先通过 `gem12-ctl preview` 确认无误再同步真机。
- 任何时刻只能由**单个进程**访问 `/dev/gem12-lcd`；请勿同时运行 `fprintd` 或其他占用 `3274:8012` 的指纹客户端。
- HTTP 推送端口（默认 `9180/tcp`）仅限内网使用，切勿直接暴露到公网。

## 许可证

采用 [MIT](LICENSE-MIT) 或 [Apache-2.0](LICENSE-APACHE) 双许可，与上游 `aoostar-rs` / `gem12-pve-display` 保持一致。
