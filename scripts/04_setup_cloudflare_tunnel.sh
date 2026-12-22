#!/bin/bash
set -e
# ==============================================================================
# 04_setup_cloudflare_tunnel.sh
# Bat bao mat dang nhap/API Key (~/.mi50_gateway_auth.env) & cai cloudflared
# Khong gan san ten mien hay mat khau ca nhan nao.
# ==============================================================================

AUTH_FILE="$HOME/.mi50_gateway_auth.env"

echo "=================================================================="
echo "  CAU HINH CLOUDFLARE TUNNEL & BAO MAT DANG NHAP CHO GATEWAY (:8000)"
echo "=================================================================="

read -r -p "1. Nhap ten tai khoan quan tri Web (Enter = admin): " IN_USER
IN_USER="${IN_USER:-admin}"

read -r -s -p "2. Nhap mat khau quan tri Web (>= 8 ky tu, Enter = tu sinh ngau nhien): " IN_PASS
echo ""
if [ -z "$IN_PASS" ]; then
  IN_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  echo "-> Da tu sinh mat khau & API Key: $IN_PASS"
fi

cat <<EOF > "$AUTH_FILE"
export HUB_ADMIN_USER="$IN_USER"
export HUB_ADMIN_PASS="$IN_PASS"
export HUB_API_KEY="$IN_PASS"
EOF
chmod 600 "$AUTH_FILE"
echo "[OK] Da luu cau hinh bao mat tai $AUTH_FILE (chmod 600)."

sudo systemctl restart mi50-gateway.service 2>/dev/null || true

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "-> 1: Install cloudflared (APT repo pkg.cloudflare.com + fallback .deb)..."
  sudo mkdir -p --mode=0755 /usr/share/keyrings
  if curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null && \
     echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null && \
     sudo apt-get update && sudo apt-get install -y cloudflared; then
    echo "[OK] Da cai cloudflared qua APT."
  else
    wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
    sudo dpkg -i /tmp/cloudflared.deb
    rm -f /tmp/cloudflared.deb
  fi
fi

echo ""
echo "Ban muon gan Cloudflare Tunnel Token ngay bay gio? (Lay tu dash.cloudflare.com -> Protect & connect -> Networking -> Tunnels -> Debian 64-bit)"
read -r -p "Dan Token Tunnel (hoac nhan Enter de bo qua, xem CLOUDFLARE_TUNNEL_GUIDE.md): " CF_TOKEN
if [ -n "$CF_TOKEN" ]; then
  sudo cloudflared service install "$CF_TOKEN"
  sudo mkdir -p /etc/systemd/system/cloudflared.service.d
  sudo tee /etc/systemd/system/cloudflared.service.d/http2.conf >/dev/null <<'EOF'
[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
Restart=always
RestartSec=3
EOF
  sudo systemctl daemon-reload
  sudo systemctl restart cloudflared.service
  echo "[OK] Da cai & bat cloudflared.service (--protocol http2)!"
  echo "-> Vao Tunnels -> Add route -> Published application -> Path DE TRONG -> Service URL: http://127.0.0.1:8000"
else
  echo "-> Bo qua buoc token. Khi cai tren Cloudflare Dashboard: Add route -> Published application -> Path DE TRONG -> Service URL: http://127.0.0.1:8000"
fi
