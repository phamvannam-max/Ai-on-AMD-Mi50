# `mi50_ai_local_share_github` — Hệ thống AI Local AMD MI50 (`gfx906`) Lai Go + Python

Bộ cài đặt & điều khiển AI Local tối ưu cho **1–N card AMD Radeon Instinct MI50 / Radeon Pro VII (`1002:66a1`, 16GB HBM2)** trên **Ubuntu 22.04 (Main X99)**, dùng kiến trúc lai:
- **Go Gateway (`go_gateway/`, cổng `:8000`):** Web Console, OpenAI API `/v1/*` và **SSE Token Reverse-Proxy tốc độ cao (`FlushInterval: -1`)** nối thẳng `llama-server (:1234)`, tối thiểu hóa độ trễ khi stream token cho **DeepSeek Harness**.
- **Python Hardware Controller (`python_ctrl/`, cổng `:8001`):** Quét card MI50 & cảm biến nhiệt/công suất qua sysfs, đọc header `.gguf` tính Auto-VRAM, điều khiển quạt Main X99 (`nct6793` / `nct6775`), Boot Guardian chống mất card X99, và công cụ cập nhật qua SSH từ Windows.

---

## 1. Kiến trúc tổng thể

```mermaid
flowchart LR
    WEB["Trinh duyet LAN / DeepSeek Harness\nhttp://<IP-UBUNTU>:8000"] -->|"HTTP / SSE / Bearer Auth"| GO["Go Gateway (:8000)\nmi50-gateway"]
    CF["Cloudflare Tunnel (Tuy chon)\nhttps://llm.example.net"] -->|"http://127.0.0.1:8000"| GO
    GO -->|"/v1/* (Zero-copy SSE Flush)"| LLAMA["llama-server (:1234)\nROCm 6.3 gfx906"]
    GO -->|"/api/* (JSON RPC)"| PY["Python HW Controller (:8001)\nhw_controller.py"]
    PY -->|"spawn + HIP_VISIBLE_DEVICES + --tensor-split"| LLAMA
    FAN["05_mi50_fan_control.py\n(systemd mi50-fan)"] -->|"PWM nct6793 + Power Cap 120-190W"| HW["Main X99 + Card MI50 (1..N)"]
```

---

## 2. Tính năng nổi bật trên Web Console (`http://<IP-UBUNTU>:8000`)

1. **Điều khiển từ xa qua IP dạng Web:**
   - Mở trực tiếp `http://<IP-UBUNTU>:8000/` trong mạng LAN (không cần tên miền nếu chạy nội bộ).
   - **Chọn thư mục chứa mô hình tùy ý** (`~/models`, `~/.lmstudio/models`, hoặc thêm bất kỳ ổ đĩa/thư mục nào qua giao diện Web — lưu tại `~/.mi50_model_dirs.json`).
   - **Chọn GPU linh hoạt:**
     - `auto`: Vừa 1 card chạy 1 card, model lớn tự chia đa card.
     - `equal`: Chia đều 100% tải (`50:50` / `33:33:33` / `25:25:25:25`).
     - `manual`: Nhập tay chọn card (`1`, `1,2`, `1,3`, `1,2,3`) và nhập tay tỷ lệ `--tensor-split` (ví dụ `50,50` hoặc `40,30,30`).
   - **Context Window (`8K`–`256K` / Auto), Out `max_tokens`, Split Mode (`layer`), Cache Reuse (`512`), FlashAttention (`-fa on`), `HIP_FORCE_DEV_KERNARG=1`, `-DGGML_HIP_GRAPHS=ON`, Test Run nhanh AI & đo `tok/s` trực tiếp**.
   - **Bao mat lan dau (`ac.db`), Chong spam dang nhap, Bat buoc API Key (`.txt`), Xoa model 5 lan + `"Xac nhan xoa"`, Tai `.gguf`/`.GGUF` xac nhan `yes` va Cau hinh IP Tinh / DHCP**.
   - **Dọn cài đặt dự án cũ (`scripts/00_clean_old_install.sh`):** Tự động dọn các dịch vụ/file thừa cũ (`mi50-ai`, `lms`, `04_web_dashboard`, `translator`, `pci=realloc`) khi cài đặt từ đầu mà vẫn giữ nguyên kho `.gguf` và token/auth.
   - **Quản lý API Key & Token Ledger bằng Go (`~/.mi50_api_tokens.txt`):** Tạo danh sách API Key con kèm **Tên ghi chú** & **Giới hạn Token**, Go tự động đếm `Input / Cache / Output` token trên luồng SSE/JSON, khóa `429`/`403` khi hết hạn mức hoặc bị khóa, tải xuống file `.txt`, và **phân quyền cứng Admin (chọn/bật/tắt model) vs Tài khoản con (chỉ dùng AI & xem token)**.
   - **Giám sát card MI50 & Làm mát Main X99:** Hiển thị VRAM, Edge/Junction/HBM2 °C, `Watt / Cap W`, tốc độ khe PCIe; cho phép đổi chế độ quạt X99 (`auto` / `cool` / `quiet` / `manual %`) và đặt trần công suất (`120W` / `150W` / `170W` / `190W`) ngay trên Web.
2. **Chọn mô hình chạy mặc định khi mở máy (`autostart`):** Lưu tại `~/.mi50_default_model.json`, tự nạp ngay sau khi máy khởi động xong.
3. **Cài đặt nhanh từ Windows bằng SSH:** Chạy **`CAI_DAT_HE_THONG_MOI.bat`** (giao diện theo dõi `%` tiến độ, chọn tên máy/IP/user/mật khẩu, hỗ trợ Ubuntu & Debian kèm âm thanh báo khi xong) hoặc dùng `windows_deploy/DEPLOY_TO_UBUNTU.bat`.
4. **Link API Copy nhanh & YAML cho DeepSeek Harness:** Hiển thị sẵn URL `/v1`, `/v1/models`, kiểm tra ngưỡng `contextWindow - maxTokens >= 65536` và copy nhanh YAML cấu hình `cordis.patch.yml`.

---

## 3. Hướng dẫn cài đặt nhanh

### Cách A — Cài & triển khai từ máy Windows (cùng mạng LAN qua SSH)
1. Nhấn đúp **`CAI_DAT_HE_THONG_MOI.bat`** ở thư mục gốc -> nhập **Tên máy**, **IP Ubuntu/Debian**, **User SSH**, **Mật khẩu** -> bấm **Xác nhận & Bắt đầu Cài đặt** (tự cài `paramiko`, hiển thị tiến độ `%`, từng phần đang cài và phát âm thanh khi xong).
2. Hoặc dùng CLI: chạy `windows_deploy\INSTALL_WINDOWS.bat` rồi `windows_deploy\DEPLOY_TO_UBUNTU.bat` (lưu cấu hình cục bộ tại `windows_deploy/config.local.json`, không đẩy khi chia sẻ mã nguồn).
3. Sau này khi cần nâng cấp, chỉ cần tải lại file thay thế hoặc chạy lại `CAI_DAT_HE_THONG_MOI.bat` (chế độ cài nhanh Services).

### Cách B — Cài trực tiếp trên máy Ubuntu
```bash
cd ~/mi50_ai_local_share_github
chmod +x scripts/*.sh python_ctrl/*.py
bash ./scripts/INSTALL_ALL_ON_UBUNTU.sh
```
> Sau lần cài đầu tiên có cập nhật GRUB (`reboot=cold,pci`), chạy `sudo poweroff` 10 giây rồi bật lại để Main X99 nhận đủ PCIe & module quạt `nct6775`.

---

## 4. Mở truy cập Internet an toàn qua Cloudflare Tunnel (Tùy chọn)
Xem hướng dẫn chi tiết từng bước (dùng tên miền riêng của bạn) tại: [CLOUDFLARE_TUNNEL_GUIDE.md](CLOUDFLARE_TUNNEL_GUIDE.md) hoặc chạy trực tiếp trên Ubuntu:
```bash
bash ~/mi50_ai_local_share_github/scripts/04_setup_cloudflare_tunnel.sh
```

---

## 5. Đưa dự án lên GitHub (Chia sẻ công khai)
Thư mục `mi50_ai_local_share_github` và tệp nén `mi50_ai_local_share_github.zip` đã được lọc sạch thông tin cá nhân/IP nội bộ (`config.local.json`, `.env`, `.mi50_api_tokens.txt` đã nằm trong `.gitignore`).

Để đẩy lên GitHub:
```bash
cd mi50_ai_local_share_github
git init
git branch -M main
git add .
git commit -m "MI50 AI Local Go+Python Gateway with Token Ledger & Auto-VRAM"
git remote add origin https://github.com/<USERNAME>/<REPO>.git
git push -u origin main
```
Hoặc kéo thả trực tiếp các file bên trong `mi50_ai_local_share_github` (hoặc giải nén `mi50_ai_local_share_github.zip`) lên giao diện **Upload files** của repository GitHub.
