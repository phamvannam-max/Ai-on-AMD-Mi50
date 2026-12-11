# Hướng dẫn Cài đặt Cloudflare Tunnel & Bảo mật Auth (Chia sẻ công khai)

Mặc định `mi50-gateway` (`:8000`) chạy ở chế độ **LAN Open** (không yêu cầu mật khẩu khi bạn dùng trong mạng nội bộ `http://<IP-LAN>:8000`).  
**Trước khi đưa hệ thống ra Internet qua Cloudflare Tunnel**, bạn **bắt buộc** phải bật lớp xác thực (Web Login + Bearer API Key).

> Lưu ý: Mọi tên miền ví dụ trong tài liệu này đều dùng dạng tổng quát (`ai.your-domain.com`), hãy thay bằng tên miền riêng của bạn trên Cloudflare.

---

## Bước 1 — Bật xác thực Tài khoản & API Key trên Ubuntu

Chạy script cấu hình tương tác có sẵn:
```bash
bash ~/mi50_ai_local_share_github/scripts/04_setup_cloudflare_tunnel.sh
```
Hoặc tạo thủ công file `~/.mi50_gateway_auth.env`:
```bash
cat <<'EOF' > ~/.mi50_gateway_auth.env
export HUB_ADMIN_USER="your_admin_user"
export HUB_ADMIN_PASS="Your_Strong_Password_Here"
export HUB_API_KEY="Your_Strong_API_Key_Here"
EOF
chmod 600 ~/.mi50_gateway_auth.env
sudo systemctl restart mi50-gateway.service
```

Kiểm tra nhanh trạng thái bảo mật:
```bash
curl -sS http://127.0.0.1:8000/health
# Ket qua phai co: "auth_enabled": true
```
- Khi `auth_enabled = true`:
  - Truy cập Web Console qua trình duyệt sẽ chuyển sang trang `/login` (có khóa chống dò mật khẩu 15 phút nếu sai quá 5 lần).
  - Mọi yêu cầu API (`/v1/chat/completions`, `/v1/models`, `/api/*`) bắt buộc phải có header:
    `Authorization: Bearer <HUB_API_KEY>`

---

## Bước 2 — Tạo Tunnel trên Cloudflare Zero Trust

1. Đăng nhập [Cloudflare Zero Trust Dashboard](https://one.dash.cloudflare.com/) (cần có 1 tên miền đã trỏ DNS về Cloudflare).
2. Vào **Networks → Tunnels → Create a tunnel → Cloudflared**.
3. Đặt tên tunnel (ví dụ `mi50-ai-home`) → sao chép **Tunnel Token** (chuỗi bắt đầu bằng `eyJ...`).
4. Cài `cloudflared` lên Ubuntu (nếu chưa cài bằng script bước 1):
   ```bash
   wget -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
   sudo dpkg -i /tmp/cloudflared.deb
   sudo cloudflared service install <DAN_TUNNEL_TOKEN_CUA_BAN>
   ```
5. Khuyên dùng giao thức **HTTP/2** (`--protocol http2`) để kết nối ổn định, tránh rớt gói QUIC ở một số nhà mạng:
   ```bash
   sudo mkdir -p /etc/systemd/system/cloudflared.service.d
   sudo tee /etc/systemd/system/cloudflared.service.d/http2.conf >/dev/null <<'EOF'
   [Service]
   Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
   Restart=always
   RestartSec=3
   EOF
   sudo systemctl daemon-reload
   sudo systemctl restart cloudflared.service
   ```
6. Quay lại Cloudflare Dashboard → tab **Public Hostname → Add a public hostname**:
   - **Subdomain:** `ai` (ví dụ thành `ai.your-domain.com`)
   - **Domain:** chọn tên miền của bạn (`your-domain.com`)
   - **Service Type:** `HTTP`
   - **URL:** `127.0.0.1:8000`

---

## Bước 3 — Kết nối DeepSeek Harness / Client từ ngoài mạng

Sau khi Public Hostname hoạt động:
- **Web Dashboard từ xa:** `https://ai.your-domain.com` (đăng nhập bằng `HUB_ADMIN_USER` / `HUB_ADMIN_PASS`).
- **Base URL cho DeepSeek Harness / OpenAI Client (`cordis.patch.yml`):**
  ```yaml
  model:
    id: "ten-file-model.gguf"
    provider: openai
    api: openai-completions
    baseUrl: "https://ai.your-domain.com/v1"
    apiKey: "<HUB_API_KEY_CUA_BAN>"
    contextWindow: 65536
    maxTokens: 8192
    compat:
      supportsDeveloperRole: false
      maxTokensField: max_tokens
  ```

---

## Bước 4 — Lưu ý kỹ thuật khi dùng qua Cloudflare

1. **Giới hạn 100 giây timeout của Cloudflare Proxy:** Cloudflare cắt kết nối HTTP nếu server không gửi dữ liệu gì quá `100s`. Luôn bật **`stream: true`** trong client/Harness; `mi50-gateway` (Go) đẩy ngay từng SSE token về trình duyệt/Harness giúp kết nối luôn có dữ liệu. Với các prompt quá dài cần prefill trên `100s` (không trả byte nào), hãy dùng kết nối qua **IP LAN trực tiếp** hoặc **Tailscale VPN**.
2. **Bảo vệ tuyệt đối thông tin cá nhân:** Không commit file `~/.mi50_gateway_auth.env`, `windows_deploy/config.local.json` hoặc Cloudflare Tunnel Token lên Git công khai.
