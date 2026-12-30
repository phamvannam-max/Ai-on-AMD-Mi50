#!/usr/bin/env bash
# Cai dat MI50 Code Mode (Deno user-space + Proxy noi bo 127.0.0.1:8090 + Orchestrator 127.0.0.1:8091)
# KHONG can sua llama-server (:1234), KHONG cho phep sandbox cham cong quan tri :8000.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR="${HOME:-/home/ai}"

echo "[1/3] Kiem tra / cai dat Deno (user-space ~/.deno/bin/deno)..."
if [ ! -x "$HOME_DIR/.deno/bin/deno" ] && ! command -v deno >/dev/null 2>&1; then
  curl -fsSL https://deno.land/install.sh | sh -s -- --no-modify-path
fi
if [ -x "$HOME_DIR/.deno/bin/deno" ]; then
  "$HOME_DIR/.deno/bin/deno" --version | head -n 2
else
  deno --version | head -n 2
fi

echo "[2/3] Tao file cau hinh whitelist & secret vault (neu chua co)..."
if [ ! -f "$HOME_DIR/.mi50_codemode_services.json" ]; then
  cp "$APP_DIR/services.example.json" "$HOME_DIR/.mi50_codemode_services.json"
  chmod 600 "$HOME_DIR/.mi50_codemode_services.json"
fi
if [ ! -f "$HOME_DIR/.mi50_codemode_secrets.env" ]; then
  cat <<'EOF' > "$HOME_DIR/.mi50_codemode_secrets.env"
# Dat API Key that cua dich vu ngoai o day (chmod 600 - KHONG bao gio lo ra Deno hay LLM)
# EXAMPLE_ERP_API_KEY=replace_with_real_key
EOF
  chmod 600 "$HOME_DIR/.mi50_codemode_secrets.env"
fi
if [ ! -f "$HOME_DIR/.mi50_codemode_config.json" ]; then
  echo '{"enabled": true, "mode": "auto", "strategy": "auto", "reasoning_effort": "low"}' > "$HOME_DIR/.mi50_codemode_config.json"
fi

echo "[3/3] Cai dat systemd service mi50-codemode.service..."
cat <<EOF | sudo tee /etc/systemd/system/mi50-codemode.service >/dev/null
[Unit]
Description=MI50 Code Mode Middleware (Proxy :8090 + Deno Orchestrator :8091)
After=network-online.target mi50-relay-hub.service

[Service]
Type=simple
User=$(whoami)
Environment="PATH=$HOME_DIR/.deno/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/usr/bin/python3 -u $APP_DIR/codemode_server.py
OOMScoreAdjust=-500
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now mi50-codemode.service
sleep 2
curl -sS -m 5 http://127.0.0.1:8091/health || true
echo ""
echo "DONE: MI50 Code Mode da san sang! Goi API /v1/chat/completions voi model=\"local-gguf-codemode\"."
