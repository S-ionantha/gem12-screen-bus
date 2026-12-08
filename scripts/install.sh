#!/usr/bin/env bash
# SPDX-License-Identifier: MIT OR Apache-2.0
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPT_DIR="/opt/gem12"
ETC_DIR="/etc/gem12"

install -d -m 0755 "$OPT_DIR/bin" "$OPT_DIR/providers" "$ETC_DIR/providers.d" "$ETC_DIR/pages.d" "$ETC_DIR/fonts"

install -m 0644 "$ROOT_DIR/src/gem12_png.py" "$OPT_DIR/bin/gem12_png.py"
install -m 0755 "$ROOT_DIR/src/gem12_busd.py" "$OPT_DIR/bin/gem12-busd"
install -m 0755 "$ROOT_DIR/src/gem12_ctl.py" "$OPT_DIR/bin/gem12-ctl"
install -m 0755 "$ROOT_DIR/src/providers/pve_host.py" "$OPT_DIR/providers/pve_host.py"

for font in DejaVuSans.ttf DejaVuSans-Bold.ttf DejaVuSansMono.ttf DejaVuSansMono-Bold.ttf; do
    if [[ -f "/usr/share/fonts/truetype/dejavu/$font" ]]; then
        ln -sf "/usr/share/fonts/truetype/dejavu/$font" "$ETC_DIR/fonts/$font"
    fi
done

install -m 0644 "$ROOT_DIR/deploy/udev/99-gem12.rules" /etc/udev/rules.d/99-gem12.rules
install -m 0644 "$ROOT_DIR/deploy/systemd/gem12-busd.service" /etc/systemd/system/gem12-busd.service
install -m 0644 "$ROOT_DIR/deploy/systemd/gem12-display.service" /etc/systemd/system/gem12-display.service

if [[ ! -f "$ETC_DIR/busd.json" ]]; then
    install -m 0644 "$ROOT_DIR/examples/busd.example.json" "$ETC_DIR/busd.json"
    echo "Installed example $ETC_DIR/busd.json (edit before enabling services)"
fi

udevadm control --reload-rules
udevadm trigger --subsystem-match=tty --action=change || true
udevadm settle || true
systemctl daemon-reload

echo "Installed gem12-screen-bus to $OPT_DIR."
echo "Next: ensure asterctl is in $OPT_DIR/bin/asterctl, configure $ETC_DIR, preview with 'gem12-ctl preview', then enable services."
