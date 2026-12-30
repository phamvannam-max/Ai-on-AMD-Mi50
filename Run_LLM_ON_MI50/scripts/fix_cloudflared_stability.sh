#!/usr/bin/env bash
# MI50 Anti-502 & Cloudflare Tunnel Auto-Recovery Installer
# - Chuyen cloudflared sang HTTP/2 + IPv4 (tranh VN FTTH chan UDP 7844 QUIC khi upload lon)
# - Toi uu TCP Keepalive (20s) + MTU Probing + BBR + tat slow_start_after_idle (chong cat idle 5 phut)
# - Cai dat systemd timer watchdog 30s chi restart cloudflared khi 0/4 ket noi trong 90s (KHONG cham llama-server)
set -euo pipefail

NO_RESTART_CF=0
for arg in "$@"; do
  if [ "$arg" = "--no-restart-cf" ]; then
    NO_RESTART_CF=1
  fi
done

echo "[1/4] Toi uu TCP kernel (keepalive=20s, MTU probing, 7.5MB buffer, BBR)..."
BBR_OK=0
if modprobe tcp_bbr 2>/dev/null; then
  if sysctl net.ipv4.tcp_available_congestion_control 2>/dev/null | grep -qw bbr; then
    BBR_OK=1
  fi
fi

cat <<'EOF' > /etc/sysctl.d/99-mi50-cloudflared.conf
# MI50 Cloudflare Tunnel stability (anti-502 / anti-ISP NAT drop / HTTP2 keepalive)
net.core.rmem_max = 7500000
net.core.wmem_max = 7500000
net.ipv4.tcp_keepalive_time = 20
net.ipv4.tcp_keepalive_intvl = 10
net.ipv4.tcp_keepalive_probes = 6
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_slow_start_after_idle = 0
EOF

if [ "$BBR_OK" -eq 1 ]; then
  echo "tcp_bbr" > /etc/modules-load.d/mi50-bbr.conf
  cat <<'EOF' >> /etc/sysctl.d/99-mi50-cloudflared.conf
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
EOF
  echo "  -> Da bat TCP BBR + fq."
else
  echo "  -> Kernel khong co module tcp_bbr, giu nguyen cubic + fq_codel."
fi

sysctl --system >/dev/null || true

echo "[2/4] Cau hinh cloudflared.service (HTTP/2 + IPv4 + metrics 127.0.0.1:20245)..."
mkdir -p /etc/systemd/system/cloudflared.service.d
cat <<'EOF' > /etc/systemd/system/cloudflared.service.d/mi50-stability.conf
[Unit]
StartLimitIntervalSec=0

[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
Environment="TUNNEL_EDGE_IP_VERSION=4"
Environment="TUNNEL_METRICS=127.0.0.1:20245"
Environment="TUNNEL_GRACE_PERIOD=30s"
Environment="TUNNEL_RETRIES=10"
OOMScoreAdjust=-900
Restart=always
RestartSec=3
EOF

echo "[3/4] Cai dat watchdog tu phuc hoi 502 (mi50-tunnel-watchdog.timer moi 30s)..."
cat <<'EOF' > /usr/local/bin/mi50-tunnel-watchdog.sh
#!/usr/bin/env bash
# Watchdog chong 502/1033: kiem tra :8000/health va cloudflared :20245/ready moi 30s.
# - Origin :8000/health: chi restart mi50-relay-hub.service sau 2 lan fail lien tiep (60s).
# - Cloudflared: CHI restart khi readyConnections == 0 lien tiep 3 lan (90s) — KHONG giet tunnel dang song 1-3 ket noi!
set -u

STATE_DIR="/run/mi50-tunnel-watchdog"
LOG_FILE="/var/log/mi50-tunnel-watchdog.log"
mkdir -p "$STATE_DIR"

log_msg() {
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S')"
  echo "[$ts] $1" >> "$LOG_FILE"
  if [ -f "$LOG_FILE" ] && [ "$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)" -gt 400 ]; then
    tail -n 200 "$LOG_FILE" > "${LOG_FILE}.tmp" && mv "${LOG_FILE}.tmp" "$LOG_FILE"
  fi
}

# 1) Kiem tra Origin Edge (:8000/health)
HUB_FAIL_FILE="$STATE_DIR/hub_fail"
HUB_FAIL="$(cat "$HUB_FAIL_FILE" 2>/dev/null || echo 0)"
if curl -fsS -m 5 http://127.0.0.1:8000/health >/dev/null 2>&1; then
  echo 0 > "$HUB_FAIL_FILE"
else
  HUB_FAIL=$((HUB_FAIL + 1))
  echo "$HUB_FAIL" > "$HUB_FAIL_FILE"
  log_msg "WARN: http://127.0.0.1:8000/health that bai ($HUB_FAIL/2)"
  if [ "$HUB_FAIL" -ge 2 ]; then
    log_msg "ACTION: Restart mi50-relay-hub.service (giu nguyen llama-server)"
    systemctl restart mi50-relay-hub.service || true
    echo 0 > "$HUB_FAIL_FILE"
  fi
fi

# 2) Kiem tra Cloudflare Tunnel metrics (http://127.0.0.1:20245/ready)
CF_FAIL_FILE="$STATE_DIR/cf_fail"
CF_FAIL="$(cat "$CF_FAIL_FILE" 2>/dev/null || echo 0)"
CF_BODY="$(curl -sS -m 5 http://127.0.0.1:20245/ready 2>/dev/null || true)"
CF_READY="$(echo "$CF_BODY" | sed -n 's/.*"readyConnections":\([0-9][0-9]*\).*/\1/p' | head -n 1)"
CF_READY="${CF_READY:-0}"

if [ "$CF_READY" -ge 1 ]; then
  echo 0 > "$CF_FAIL_FILE"
else
  CF_FAIL=$((CF_FAIL + 1))
  echo "$CF_FAIL" > "$CF_FAIL_FILE"
  log_msg "WARN: cloudflared readyConnections=$CF_READY (mat het ket noi) ($CF_FAIL/3)"
  if [ "$CF_FAIL" -ge 3 ]; then
    log_msg "ACTION: Restart cloudflared.service vi mat het 0/4 ket noi trong 90s"
    systemctl restart cloudflared.service || true
    echo 0 > "$CF_FAIL_FILE"
  fi
fi
EOF
chmod 755 /usr/local/bin/mi50-tunnel-watchdog.sh

cat <<'EOF' > /etc/systemd/system/mi50-tunnel-watchdog.service
[Unit]
Description=MI50 Anti-502 Tunnel & Edge Watchdog
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mi50-tunnel-watchdog.sh
EOF

cat <<'EOF' > /etc/systemd/system/mi50-tunnel-watchdog.timer
[Unit]
Description=Run MI50 Anti-502 Watchdog every 30s

[Timer]
OnBootSec=45s
OnUnitActiveSec=30s
AccuracySec=5s
Unit=mi50-tunnel-watchdog.service

[Install]
WantedBy=timers.target
EOF

echo "[4/4] Nap systemd daemon & bat mi50-tunnel-watchdog.timer..."
systemctl daemon-reload
systemctl enable --now mi50-tunnel-watchdog.timer

if [ "$NO_RESTART_CF" -eq 0 ]; then
  echo "  -> Restart cloudflared.service..."
  systemctl restart cloudflared.service
else
  echo "  -> Bo qua restart cloudflared trong phien SSH (--no-restart-cf)."
fi
echo "DONE: MI50 Anti-502 + Watchdog da cai dat thanh cong."
