#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=================================================================="
echo "  CAI DAT TU DONG TRONG SO GPU & CONTEXT WINDOW CHO N CARD MI50"
echo "=================================================================="

echo "[1/4] Quet tat ca card AMD MI50 (1002:66a1) dang gan tren may..."
lspci -nn | grep -i "66a1" || echo "  (Chua thay card 66a1 qua lspci)"
python3 "$SCRIPT_DIR/MI50_Relay_Hub/ubuntu_agent.py" --print-plan

echo ""
echo "[2/4] Khoa vinh vien mi50-ai.service & lms (chi dung 1 trinh dieu khien AI duy nhat)..."
echo "$USER ALL=(ALL) NOPASSWD: /bin/systemctl stop mi50-ai.service, /usr/bin/systemctl stop mi50-ai.service, /bin/systemctl disable --now mi50-ai.service, /usr/bin/systemctl disable --now mi50-ai.service, /bin/systemctl mask mi50-ai.service, /usr/bin/systemctl mask mi50-ai.service, /bin/systemctl disable --now mi50-ai.service llm-model.service mi50fan.service, /usr/bin/systemctl disable --now mi50-ai.service llm-model.service mi50fan.service, /bin/systemctl mask mi50-ai.service llm-model.service mi50fan.service, /usr/bin/systemctl mask mi50-ai.service llm-model.service mi50fan.service, /bin/systemctl restart mi50-py-hub.service, /usr/bin/systemctl restart mi50-py-hub.service, /bin/systemctl restart mi50-relay-hub.service, /usr/bin/systemctl restart mi50-relay-hub.service, /bin/systemctl restart mi50-ubuntu-agent.service, /usr/bin/systemctl restart mi50-ubuntu-agent.service, /usr/bin/python3 $SCRIPT_DIR/09_mi50_boot_guardian.py --dpm high, /usr/bin/python3 $SCRIPT_DIR/09_mi50_boot_guardian.py --dpm auto, /usr/bin/python3 $SCRIPT_DIR/09_mi50_boot_guardian.py --equalize-pcie, /bin/systemctl reboot, /usr/bin/systemctl reboot, /bin/systemctl poweroff, /usr/bin/systemctl poweroff" | sudo tee /etc/sudoers.d/mi50-ai >/dev/null
sudo chmod 440 /etc/sudoers.d/mi50-ai
sudo visudo -cf /etc/sudoers.d/mi50-ai || sudo rm -f /etc/sudoers.d/mi50-ai
sudo systemctl disable --now mi50-ai.service llm-model.service mi50fan.service 2>/dev/null || true
sudo systemctl mask mi50-ai.service llm-model.service mi50fan.service 2>/dev/null || true
lms unload --all 2>/dev/null || true
lms daemon down 2>/dev/null || true
pkill -9 -x llmster 2>/dev/null || true
pkill -9 -x lm-studio 2>/dev/null || true
pkill -9 -f '/[0]4_web_dashboard\.py' 2>/dev/null || true

echo "[3/4] Cai dich vu quat PWM thong minh cho tat ca card MI50..."
sudo modprobe nct6775 2>/dev/null || sudo modprobe it87 2>/dev/null || true
echo "nct6775" | sudo tee /etc/modules-load.d/mi50-fan.conf >/dev/null || true
if [ -f "$SCRIPT_DIR/05_mi50_fan_control.py" ]; then
  sudo tee /etc/systemd/system/mi50-fan.service >/dev/null <<EOF
[Unit]
Description=AMD MI50 Smart Fan Control (Load + Power + Edge/Junction/HBM2)
After=multi-user.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u $SCRIPT_DIR/05_mi50_fan_control.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now mi50-fan.service || true
  sudo systemctl restart mi50-fan.service || true
fi

echo "[4/5] Cai & khoi dong Go+Python Hybrid Hub (:8000) + Ubuntu Agent (tu tinh theo N card)..."
if [ ! -f "$HOME/.mi50_hub_secrets.env" ]; then
  NEWADM="$(openssl rand -hex 8)"
  cat <<SEC > "$HOME/.mi50_hub_secrets.env"
export HUB_ADMIN_PASS="$NEWADM"
export HUB_UBUNTU_PASS="ub_$(openssl rand -hex 8)"
export HUB_API_KEY="$NEWADM"
SEC
  chmod 600 "$HOME/.mi50_hub_secrets.env"
  echo "=== MAT KHAU QUAN TRI MOI (LUU LAI): $NEWADM ==="
fi

if ! command -v go >/dev/null 2>&1; then
  sudo apt-get update && sudo apt-get install -y golang-go || true
fi
GO_EDGE_DIR="$SCRIPT_DIR/MI50_Relay_Hub/go_edge"
if command -v go >/dev/null 2>&1 && [ -f "$GO_EDGE_DIR/main.go" ]; then
  (cd "$GO_EDGE_DIR" && go build -o mi50-go-edge .) || true
fi

cat <<EOF > "$HOME/mi50_py_hub_only.sh"
#!/bin/bash
source "$HOME/.mi50_hub_secrets.env"
export PORT=8001
exec python3 -u "$SCRIPT_DIR/MI50_Relay_Hub/relay_server.py"
EOF

cat <<EOF > "$HOME/mi50_relay_only.sh"
#!/bin/bash
source "$HOME/.mi50_hub_secrets.env"
GO_BIN="$SCRIPT_DIR/MI50_Relay_Hub/go_edge/mi50-go-edge"
if [ -x "\$GO_BIN" ]; then
  exec "\$GO_BIN" -listen :8000 -py http://127.0.0.1:8001 -llama http://127.0.0.1:1234
fi
export PORT=8000
exec python3 -u "$SCRIPT_DIR/MI50_Relay_Hub/relay_server.py"
EOF

cat <<'EOF' > "$HOME/mi50_agent_only.sh"
#!/bin/bash
source "$HOME/.mi50_hub_secrets.env"
export HUB_USER="ubuntu"
export HUB_PASS="$HUB_UBUNTU_PASS"
AGENT_HUB_URL="http://127.0.0.1:8000"
if [ -x "$HOME/Run_LLM_ON_MI50/MI50_Relay_Hub/go_edge/mi50-go-edge" ]; then
  AGENT_HUB_URL="http://127.0.0.1:8001"
fi
exec python3 -u "$HOME/Run_LLM_ON_MI50/MI50_Relay_Hub/ubuntu_agent.py" "$AGENT_HUB_URL"
EOF
sed -i "s|\$HOME/Run_LLM_ON_MI50|$SCRIPT_DIR|g" "$HOME/mi50_agent_only.sh"
chmod +x "$HOME/mi50_py_hub_only.sh" "$HOME/mi50_relay_only.sh" "$HOME/mi50_agent_only.sh"

# Gioi han dung luong journald (200MB) + logrotate cho cac file log MI50 (tranh day SSD khi chay 24/7)
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/mi50-log-cap.conf >/dev/null <<EOF
[Journal]
SystemMaxUse=200M
RuntimeMaxUse=64M
EOF
sudo systemctl restart systemd-journald 2>/dev/null || true

sudo tee /etc/logrotate.d/mi50-ai >/dev/null <<EOF
$HOME/mi50_*.log $HOME/llama_server.log {
    size 20M
    rotate 3
    copytruncate
    compress
    missingok
    notifempty
}
EOF

sudo tee /etc/systemd/system/mi50-py-hub.service >/dev/null <<EOF
[Unit]
Description=MI50 Python Relay Hub (:8001)
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER
ExecStart=$HOME/mi50_py_hub_only.sh
OOMScoreAdjust=-900
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/mi50-relay-hub.service >/dev/null <<EOF
[Unit]
Description=MI50 Go Edge Gateway (:8000)
After=network-online.target mi50-py-hub.service
Wants=mi50-py-hub.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER
ExecStart=$HOME/mi50_relay_only.sh
OOMScoreAdjust=-900
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/mi50-ubuntu-agent.service >/dev/null <<EOF
[Unit]
Description=MI50 Ubuntu Agent (Auto VRAM/Context/Weight Split)
After=mi50-py-hub.service mi50-relay-hub.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=$USER
ExecStart=$HOME/mi50_agent_only.sh
KillMode=process
OOMScoreAdjust=-900
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
if [ -x "$GO_EDGE_DIR/mi50-go-edge" ]; then
  sudo systemctl enable --now mi50-py-hub.service || true
  sudo systemctl restart mi50-py-hub.service || true
else
  sudo systemctl disable --now mi50-py-hub.service 2>/dev/null || true
fi
sudo systemctl enable --now mi50-relay-hub.service mi50-ubuntu-agent.service || true
sudo systemctl restart mi50-relay-hub.service mi50-ubuntu-agent.service || true

if systemctl list-unit-files cloudflared.service >/dev/null 2>&1; then
  sudo mkdir -p /etc/systemd/system/cloudflared.service.d
  sudo tee /etc/systemd/system/cloudflared.service.d/mi50-stability.conf >/dev/null <<EOF
[Unit]
StartLimitIntervalSec=0

[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
OOMScoreAdjust=-900
Restart=always
RestartSec=3
EOF
  sudo systemctl daemon-reload
  sudo systemctl restart cloudflared.service || true
fi

echo "[5/5] Cai Boot Guardian (giu nguyen Desktop & Wi-Fi/NetworkManager)..."
if [ -f "$SCRIPT_DIR/09_mi50_boot_guardian.py" ]; then
  sudo python3 -u "$SCRIPT_DIR/09_mi50_boot_guardian.py" --install || true
fi

sudo systemctl disable --now mi50-translator.service mi50-qwen-cpu.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/mi50-translator.service /etc/systemd/system/mi50-qwen-cpu.service
rm -rf "$HOME/mi50_cpu_translator_venv" "$HOME/models/nllb"* "$HOME/.cache/huggingface/hub/models--facebook--nllb"* "$HOME/.mi50_translator_cfg.json" 2>/dev/null || true

sudo systemctl disable --now mi50-public-hub.service 2>/dev/null || true
sudo systemctl mask mi50-public-hub.service 2>/dev/null || true
sudo fuser -k 8000/tcp 2>/dev/null || true
sudo systemctl daemon-reload
sudo systemctl enable --now mi50-relay-hub.service mi50-ubuntu-agent.service
sudo systemctl restart mi50-relay-hub.service mi50-ubuntu-agent.service
sleep 3
curl -s -o /dev/null -w "HTTP_CODE=%{http_code}\n" http://127.0.0.1:8000/login
echo "HOAN TAT! Khi ban gan them card MI50 thu 3 (48 GB VRAM) va bat may, he thong tu tinh lai toan bo."
