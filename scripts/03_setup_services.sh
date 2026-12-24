#!/bin/bash
set -e
# ==============================================================================
# 03_setup_services.sh - Bien dich Go Gateway (:8000) & cai systemd services
# ==============================================================================

if [ "$(id -u)" -eq 0 ]; then
  echo "[!] Hay chay bang user thuong (co sudo)."
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ_ROOT="$(dirname "$SCRIPT_DIR")"

echo "[1/4] Kiem tra & cai Go neu chua co..."
if ! command -v go >/dev/null 2>&1; then
  sudo apt-get update && sudo apt-get install -y golang-go
fi

echo "[2/4] Bien dich Go Gateway -> $PROJ_ROOT/go_gateway/mi50-gateway..."
cd "$PROJ_ROOT/go_gateway"
go build -o mi50-gateway .
chmod +x mi50-gateway

echo "[3/4] Cap quyen sudo NOPASSWD cho dieu khien power1_cap & systemctl..."
echo "$USER ALL=(ALL) NOPASSWD: /usr/bin/tee /sys/bus/pci/devices/*/hwmon/hwmon*/power1_cap, /bin/systemctl, /usr/bin/systemctl" | sudo tee /etc/sudoers.d/mi50-ai >/dev/null
sudo chmod 440 /etc/sudoers.d/mi50-ai

echo "[4/4] Cai & bat systemd services (Go Gateway :8000 + Python HW Ctrl :8001 + Fan X99 + Guardian)..."
sudo tee /etc/systemd/system/mi50-hw-ctrl.service >/dev/null <<EOF
[Unit]
Description=MI50 Python Hardware Controller & Auto-VRAM (:8001)
After=network-online.target mi50-boot-guardian.service

[Service]
User=$USER
WorkingDirectory=$PROJ_ROOT/python_ctrl
ExecStart=/usr/bin/python3 -u $PROJ_ROOT/python_ctrl/hw_controller.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/mi50-gateway.service >/dev/null <<EOF
[Unit]
Description=MI50 Go High-Speed Web & SSE API Gateway (:8000)
After=network-online.target mi50-hw-ctrl.service

[Service]
User=$USER
WorkingDirectory=$PROJ_ROOT/go_gateway
ExecStart=$PROJ_ROOT/go_gateway/mi50-gateway -listen :8000 -llama http://127.0.0.1:1234 -ctrl http://127.0.0.1:8001
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/mi50-fan.service >/dev/null <<EOF
[Unit]
Description=MI50 Main X99 PWM Fan & 190W Thermal Guard
After=network.target

[Service]
Type=simple
Environment=MI50_FAN_CFG=$HOME/.mi50_fan_cfg.json
Environment=MI50_POWER_CFG=$HOME/.mi50_power_cfg.json
ExecStart=/usr/bin/python3 -u $PROJ_ROOT/python_ctrl/05_mi50_fan_control.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if [ -f "$PROJ_ROOT/python_ctrl/09_mi50_boot_guardian.py" ]; then
  sudo python3 "$PROJ_ROOT/python_ctrl/09_mi50_boot_guardian.py" --install || true
fi

sudo systemctl daemon-reload
sudo systemctl enable --now mi50-fan.service mi50-hw-ctrl.service mi50-gateway.service
sudo systemctl restart mi50-fan.service mi50-hw-ctrl.service mi50-gateway.service
sleep 2

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo "=================================================================="
echo "  [HOAN TAT] He thong Go + Python MI50 da chay!"
echo "  - Web Dashboard & API : http://${LAN_IP:-127.0.0.1}:8000/"
echo "  - Health Go Gateway   : $(curl -fsS http://127.0.0.1:8000/health || echo 'waiting...')"
echo "=================================================================="
