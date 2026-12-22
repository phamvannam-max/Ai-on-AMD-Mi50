# Hướng dẫn Cài đặt Cloudflare Tunnel & Bảo mật Auth (Chia sẻ công khai)

Mặc định `mi50-gateway` (`:8000`) chạy ở chế độ **LAN Open** (không yêu cầu mật khẩu khi bạn dùng trong mạng nội bộ `http://<IP-LAN>:8000`).  
**Trước khi đưa hệ thống ra Internet qua Cloudflare Tunnel**, bạn **bắt buộc** phải bật lớp xác thực (Web Login + Bearer API Key).

> Lưu ý: Mọi tên miền ví dụ trong tài liệu này đều dùng mẫu ẩn danh dạng `<TEN_MIEN_CUA_BAN>` (`llm.example.net`), hãy thay bằng tên miền thực tế của bạn trên Cloudflare.

---

## Bước 1 — Bật xác thực Tài khoản & API Key trên Ubuntu

Chạy script cấu hình tương tác có sẵn:
```bash
bash ~/buid_mi50_ai_local/scripts/04_setup_cloudflare_tunnel.sh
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

## Bước 2 — Tạo Tunnel trên Cloudflare (Giao diện mới 2026)

1. Đăng nhập [Cloudflare Dashboard](https://dash.cloudflare.com/) (cần có 1 tên miền đã thêm vào **Domains → Overview** và đang trạng thái `Active`).
2. Ở menu trái chọn **Protect & connect → Networking → Tunnels** → bấm **Create Tunnel**.
3. Nhập **Tunnel name** viết liền (ví dụ `mi50server`) → bấm **Create Tunnel**.
4. Tại mục **Install cloudflared connector** (hoặc **Add a replica**): chọn OS **`Debian`** (dùng chung cho Ubuntu & Debian) và kiến trúc **`64-bit`**, rồi làm theo 3 bước (hoặc dán thẳng lệnh Bước 2 / Bước 3 vào giao diện Web MI50 / `CAI_DAT_HE_THONG_MOI.bat`):
   - **1. Install cloudflared** (cài từ kho APT chính thức Cloudflare):
     ```bash
     # Add cloudflare gpg key
     sudo mkdir -p --mode=0755 /usr/share/keyrings
     curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null

     # Add this repo to your apt repositories
     echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list

     # install cloudflared
     sudo apt-get update && sudo apt-get install -y cloudflared
     ```
   - **2. Install as service** *(Khuyên dùng — tự chạy nền & tự khởi động cùng máy)*:
     ```bash
     sudo cloudflared service install <DAN_TUNNEL_TOKEN_CUA_BAN>
     ```
   - **3. Or, run tunnel (manual)** *(Hoặc chạy trực tiếp bằng `--token`)*:
     ```bash
     cloudflared tunnel run --token <DAN_TUNNEL_TOKEN_CUA_BAN>
     ```
5. *(Khuyên dùng nếu chạy dạng Service)* Bật giao thức **HTTP/2** (`TUNNEL_TRANSPORT_PROTOCOL=http2`) để kết nối ổn định, tránh rớt gói QUIC ở một số nhà mạng:
   ```bash
   sudo mkdir -p /etc/systemd/system/cloudflared.service.d
   printf '[Service]\nEnvironment="TUNNEL_TRANSPORT_PROTOCOL=http2"\nRestart=always\nRestartSec=3\n' | sudo tee /etc/systemd/system/cloudflared.service.d/http2.conf >/dev/null
   sudo systemctl daemon-reload
   sudo systemctl restart cloudflared.service
   ```
6. Khi Tunnel hiện trạng thái **Healthy**, bấm **Add route** (trên tab **Overview** hoặc **Routes**) → chọn thẻ đầu tiên **`Published application`** (*"Publish local applications to the Internet via public hostname"*), sau đó điền chính xác:
   - **Subdomain:** ví dụ `llm` (thành `<SUBDOMAIN>.<DOMAIN_CUA_BAN>`)
   - **Domain:** chọn tên miền riêng của bạn (`<DOMAIN_CUA_BAN>`)
   - **Path *(optional)*:** **ĐỂ TRỐNG hoàn toàn** (**không** điền `/v1` vào đây, vì nếu điền `/v1` sẽ không mở được giao diện Web `/` và `/setup` để tạo API Key)
   - **Service URL:** **`http://127.0.0.1:8000`** *(CHÚ Ý: bắt buộc dùng **`http://`**, **không** dùng `https://` như chữ gợi ý mặc định `https://localhost:8080` của Cloudflare)*
   - Bấm **Add route** (hoặc **Save changes**).

---

## Bước 3 — Tạo API Key trên Web MI50 & Kết nối Client

> **Lưu ý quan trọng:** Cloudflare chỉ cung cấp **tên miền HTTPS công khai** (`https://<TEN_MIEN_CUA_BAN>`), **không tự tạo API Key**. Bạn tạo API Key ngay trên giao diện Web MI50 theo bước dưới đây:

1. Mở trình duyệt vào `https://<TEN_MIEN_CUA_BAN>` (hoặc `http://<IP-LAN>:8000`), hoàn tất tạo tài khoản Quản trị tại `/setup` (`ac.db`).
2. Vào mục **Danh sách API Key, Ghi chú, Giới hạn & Số Token đã dùng (`.txt`)** → nhập **Tên ghi chú** & giới hạn token → bấm **`+ Tao API Key moi`** để nhận API Key (`sk-mi50-...`) và **Link Share API Key**.
3. Cấu hình **Base URL cho DeepSeek Harness / OpenAI Client (`cordis.patch.yml`):**
  ```yaml
  model:
    id: "ten-file-model.gguf"
    provider: openai
    api: openai-completions
    baseUrl: "https://<TEN_MIEN_CUA_BAN>/v1"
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
