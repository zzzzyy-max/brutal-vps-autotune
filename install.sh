#!/bin/bash
# Install brutal-auto template. Run as root on the VPS.
set -e
cd "$(dirname "$0")"
command -v brutalctl >/dev/null || { echo "brutalctl not found: install tcp-brutal first"; exit 1; }
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p "/root/brutal-backup-$TS"
[ -f /usr/local/bin/brutal-auto.py ] && cp /usr/local/bin/brutal-auto.py "/root/brutal-backup-$TS/" || true
install -m 755 brutal-auto.py /usr/local/bin/brutal-auto.py
install -m 644 systemd/brutal-auto.service systemd/brutal-auto.timer \
               systemd/brutal-probe.service systemd/brutal-probe.timer \
               /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now brutal-auto.timer brutal-probe.timer
echo "OK. Backup: /root/brutal-backup-$TS"
echo "Rollback: systemctl disable --now brutal-auto.timer brutal-probe.timer"
systemctl list-timers 'brutal-*' --no-pager
