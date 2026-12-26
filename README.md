![MI50 AI Local Hero Banner](assets/mi50_hero_banner.jpg)

# `MI50 AI Local` — Hệ thống AI Local AMD Instinct MI50 (`gfx906`) Lai Go + Python

Bộ cài đặt & điều khiển AI Local tối ưu cho **1–N card AMD Radeon Instinct MI50 / Radeon Pro VII (`1002:66a1`, 16GB HBM2)** trên **Ubuntu 22.04 (Main X99)** (hỗ trợ mở rộng CPU+RAM cho Ubuntu / Windows / macOS), dùng kiến trúc lai:
- **Go Edge Gateway (`:8000`):** Web Console, OpenAI API `/v1/*` và **SSE Token Reverse-Proxy tốc độ cao (`FlushInterval: -1`)** nối thẳng `llama-server (:1234)`, tối thiểu hóa độ trễ khi stream token cho **DeepSeek Harness / Hermes**.
- **Python Hub & Hardware Controller (`:8001`):** Quét card MI50 & cảm biến nhiệt/công suất qua sysfs, đọc header `.gguf` tính **Auto-VRAM `24K+32K` (chừa 500MB/GPU, ưu tiên `KV: f16`)**, chế độ **Collections (ISTA-DASLab)** ràng buộc chéo File 1 ⇄ N-gram, khóa xung **HBM2 DPM=high (≤190W)**, điều khiển quạt Main X99 (`nct6793` / `nct6775`), Boot Guardian chống mất card X99, và công cụ cập nhật **`SSH online.bat`** (Cloudflare SSH + LAN IP).

---

## Hình ảnh giao diện Web Console

### Tổng quan Web Console (Gọn gàng với công tắc gạt iOS 12 & khung xanh nổi bật)
![MI50 Web Console Overview](assets/mi50_web_console_overview.jpg)

### Khu vực chọn Model (`Truyền thống` / `[Collections]`), 5 mức VRAM `24K+32K` & `Start/Stop LLM`
![MI50 Model Control & Smart VRAM Panel](assets/mi50_model_vram_panel.jpg)

### Chế độ Cô lập GPU & Đồng bộ băng thông PCIe P2P (`mode-mi50`)
![MI50 GPU Isolation & P2P Topology](assets/mi50_gpu_isolation_p2p.jpg)

### Luồng chuyển mô hình an toàn (`Stop LLM` Vàng → Xả VRAM ~0 MB → Chờ 2s → `Start LLM` Xanh lá)
![MI50 Safe Model Switching Flow](assets/mi50_start_stop_flow.jpg)

### Tải & Hẹn giờ tải Model (HuggingFace / Collections) + Rules & Skills (`.md`) theo từng Model
![MI50 Downloader & Rules Panel](assets/mi50_downloader_rules.jpg)

### Chat thử AI Local (SSE), Quản lý API Key (`.txt`) & Công cụ cập nhật từ xa `SSH online.bat` (Cloudflare + LAN)
![MI50 Chat, API Keys & SSH Online Updater](assets/mi50_chat_keys_ssh_tool.jpg)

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
3. **Cài đặt & Cập nhật qua Windows bằng SSH:** Dùng `CAI_DAT_HE_THONG_MOI.bat` (giao diện có thanh tiến độ % & âm thanh báo) hoặc `windows_deploy/DEPLOY_TO_UBUNTU.bat` (đẩy mã nguồn, tự `go build` và cài/bật dịch vụ).
   - Dùng `mat_khau.bat` để đặt/đổi mật khẩu quản trị (`ac.db`, bắt buộc xác minh Tên máy tính + IP + Mật khẩu máy tính).
4. **Link API Copy nhanh & YAML cho DeepSeek Harness:** Hiển thị sẵn URL `/v1`, `/v1/models`, kiểm tra ngưỡng `contextWindow - maxTokens >= 65536` và copy nhanh YAML cấu hình `cordis.patch.yml`.

---

## 3. Hướng dẫn cài đặt nhanh

### Cách A — Cài & triển khai từ máy Windows (cùng mạng LAN qua SSH)
1. Cài `paramiko` lần đầu: chạy `windows_deploy\INSTALL_WINDOWS.bat`.
2. Chạy `windows_deploy\DEPLOY_TO_UBUNTU.bat`, nhập **IP Ubuntu**, **User SSH**, **Mật khẩu SSH** của máy bạn (được lưu riêng cục bộ vào `windows_deploy/config.local.json`, không đẩy khi chia sẻ mã nguồn).
3. Chọn `[3]` cho máy Ubuntu mới tinh (hoặc `[1]` nếu máy đã có ROCm 6.3 + `llama.cpp`).
4. Khi cần triển khai hoặc cập nhật lại lên máy mới, chỉ cần mở `CAI_DAT_HE_THONG_MOI.bat` (hoặc chạy `windows_deploy\DEPLOY_TO_UBUNTU.bat`).

### Cách B — Cài trực tiếp trên máy Ubuntu
```bash
cd ~/buid_mi50_ai_local
chmod +x scripts/*.sh python_ctrl/*.py
bash ./scripts/INSTALL_ALL_ON_UBUNTU.sh
```
> Sau lần cài đầu tiên có cập nhật GRUB (`reboot=cold,pci`), chạy `sudo poweroff` 10 giây rồi bật lại để Main X99 nhận đủ PCIe & module quạt `nct6775`.

---

## 4. Mở truy cập Internet an toàn qua Cloudflare Tunnel (Tùy chọn)
Xem hướng dẫn chi tiết từng bước (dùng tên miền riêng của bạn) tại: [CLOUDFLARE_TUNNEL_GUIDE.md](CLOUDFLARE_TUNNEL_GUIDE.md) hoặc chạy trực tiếp trên Ubuntu:
```bash
bash ~/buid_mi50_ai_local/scripts/04_setup_cloudflare_tunnel.sh
```

---

## 5. Checklist BIOS Main X99 & Sửa lỗi Khó khởi động / Không nhận đủ card MI50

Khi lắp **2–3+ card AMD MI50 (16GB/32GB VRAM)** trên Main Intel X99, bắt buộc chỉnh đúng các mục BIOS sau để tránh treo POST, không boot được hoặc chỉ nhận 1 card:

1. **`Above 4G Decoding` → `Enabled` (BẮT BUỘC):**
   - Nếu tắt, main X99 không đủ không gian địa chỉ PCIe 64-bit cho 2–3 card MI50 → máy sẽ treo lúc khởi động lại hoặc chỉ nhận 1 card.
2. **`Re-Size BAR Support` (nếu BIOS có) → `Disabled`:**
   - Nhiều BIOS X99 khi bật cả `Above 4G` lẫn `Resizable BAR` sẽ bị treo boot hoặc rớt card khi warm reboot.
3. **`CSM Support` → `Disabled`:** Chạy thuần UEFI GPT, tránh xung đột Option ROM nhiều card không có cổng hình.
4. **`PCIe Link Speed` từng khe (`PCIEX16`) → `Gen3`:** Không để `Auto` để tránh tụt tốc độ hoặc lỗi train link khi khởi động lại.
5. **Thao tác xử lý khi máy khó khởi động lại / rớt mất card:**
   - Dùng **Tắt máy hẳn (`sudo poweroff`)**, cắt điện/tắt công tắc nguồn **10–15 giây** cho tụ nguồn xả sạch rồi bật lại (**Cold Boot** ổn định hơn hẳn warm `reboot` trên X99 + MI50).
   - **Nguồn 8-pin riêng cho từng card:** Không dùng 1 dây chia nhánh chữ Y cho 2 card MI50 (`190W/card`); kiểm tra cắm chặt card vào khe PCIe.
   - Kiểm tra nhanh trên Ubuntu:
     ```bash
     sudo python3 ~/mi50_ai_local/python_ctrl/09_mi50_boot_guardian.py --status
     sudo python3 ~/mi50_ai_local/python_ctrl/09_mi50_boot_guardian.py --rescan
     ```
