# Bản Đồ Kiến Trúc Hệ Thống MI50 AI Local (`Run_LLM_ON_MI50`)

## 1. Sơ đồ tổng thể kết nối & luồng dữ liệu

```mermaid
flowchart LR
    subgraph Client["Máy cá nhân (Windows / Laptop / Điện thoại)"]
        DH["DeepSeek Harness / Hermes / Cline\n(Base URL: .../v1)"]
        WEB["Run_NEW_LLM.py / .bat\n(Web UI :8888 qua SSH)"]
        BLOG["Blogger SPA\nnambylocalai.blogspot.com/p/mi50-ai-hub.html"]
    end

    subgraph Cloud["Internet / Mạng ngoài"]
        CF["Cloudflare Tunnel (HTTPS)\ncloudflared --protocol http2"]
        TS["Tailscale Mesh VPN\n(IP cố định 100.x.y.z)"]
    end

    subgraph Ubuntu["Máy chủ Ubuntu 22.04 (Main X99 + Xeon E5-2680 v4)"]
        HUB["relay_server.py (:8000)\nĐăng nhập adminpro + CORS + SSE Stream"]
        AGT["ubuntu_agent.py\n(Outbound Poll + Heartbeat)"]
        LLM["llama-server (:1234)\nROCm 6.3 gfx906 + --tensor-split"]
        FAN["05_mi50_fan_control.py\nĐiều khiển quạt PWM theo nhiệt độ"]
        HW["AMD MI50 16GB (Chuan 190W/card | Ha nhiet 150-120W)\n05:00.0 | 08:00.0"]
    end

    DH -->|"HTTPS + Bearer Key"| CF
    BLOG -->|"HTTPS + Login + CORS"| CF
    CF -->|"HTTP :8000"| HUB
    HUB <-->|"Poll / Result"| AGT
    AGT -->|"127.0.0.1:1234"| LLM
    DH -->|"LAN / Tailscale :1234/v1"| LLM
    TS -->|"IP 100.x.y.z"| LLM
    WEB -->|"SSH (paramiko)"| Ubuntu
    LLM -->|"ROCm HIP gfx906"| HW
    FAN -->|"hwmon / PWM"| HW
```

---

## 2. Bản đồ File & Chức năng trong `Run_LLM_ON_MI50`

| Đường dẫn | Vai trò | Khi nào dùng |
| :--- | :--- | :--- |
| `01_setup_driver_rocm_mi50.sh` | Cài GRUB chống `AER`, cài **ROCm 6.3 (`--no-dkms`)**, build `llama.cpp` cho `gfx906`, mở port `1234` | Cài lần đầu cho máy Ubuntu mới |
| `02_check_cards_and_errors.sh` | Kiểm tra 5 bước: GRUB, số card PCIe, tốc độ khe `x16/x4/x0`, VBIOS, VRAM, nhiệt độ, lỗi `AER` | Khi mất card, treo `B2`, hoặc kiểm tra sức khỏe card |
| `03_run_any_model.py` | Menu dòng lệnh trên Ubuntu: quét `.gguf`, tải model từ HuggingFace, chạy server, cài `systemd` | Quản lý nhanh trực tiếp qua SSH |
| `04_web_dashboard.py` | Giao diện Web chạy ngay trên Ubuntu (`:8888`) | Khi muốn mở Dashboard trực tiếp trên máy Ubuntu |
| `05_mi50_fan_control.py` | Điều khiển quạt PWM trên main X99 / card MI50 theo đường cong nhiệt độ (`30%` → `100%`) | Chạy ngầm `systemd` bảo vệ nhiệt độ HBM2/VRM |
| `06_split_vram_runner.py` | Đo băng thông PCIe (GB/s) và tự chia `--tensor-split` theo `%` VRAM trống của từng card khỏe | Khi chạy 2–3 card MI50 cùng lúc |
| `07_setup_remote_tailscale.sh` | Cài Tailscale VPN tạo IP cố định `100.x.y.z` cho truy cập từ xa riêng tư | Khi dùng DeepSeek Harness / SSH từ ngoài mạng |
| `08_auto_vram_setup.sh` | Tự quét `N` card MI50, in bảng `--print-plan`, cài `mi50-fan`, Relay Hub, Agent & Boot Guardian | Khi cập nhật hoặc gắn thêm card mới |
| `09_mi50_boot_guardian.py` | Service tự động xả GPU trước `reboot`/`poweroff` và rescan/rebind card MI50 + cập nhật GRUB/initramfs | Chạy tự động mỗi lần tắt/mở máy |
| `CLEAN_OLD_MI50_SETUP.sh` | Dọn sạch cài đặt/service dự án cũ không còn dùng (`mi50-ai`, `lms`, `04_web_dashboard`, `translator`, `pci=realloc`), vẫn giữ nguyên `.gguf` & secrets | Khi nâng cấp từ bản cũ hoặc trước khi triển khai sạch |
| `INSTALL_ALL_ON_UBUNTU.sh` | Trình cài 1 lệnh từ con số 0 trên Ubuntu (Dọn cài đặt cũ + ROCm 6.3 + `llama.cpp` `-DGGML_HIP_GRAPHS=ON` + Auto-VRAM + Fan + Hub + Boot Guardian) | Cài đặt nhanh máy Ubuntu mới |
| `Run_NEW_LLM.py` / `.bat` | App Windows (click mở Web UI `:8888`), tự đăng nhập SSH bằng `paramiko`, lưu cấu hình & cài Auto-Start | Dùng hằng ngày trên máy Windows |
| `INSTALL_WINDOWS.bat` | Cài Python + `paramiko` + tạo shortcut Desktop trên máy Windows mới | Khi mang bộ cài sang máy Windows khác |
| `DEPLOY_TO_UBUNTU.bat` | Đẩy thư mục sang Ubuntu qua SFTP (`[1]` cập nhật nhanh, `[4]` cài toàn bộ từ đầu) | Triển khai & cập nhật từ Windows |
| `MI50_Relay_Hub/relay_server.py` | Web Hub trung gian (`:8001` khi chạy sau Go Edge hoặc `:8000` standalone): đăng nhập `adminpro`, CORS, SSE Stream | Khi truy cập từ xa qua Cloudflare / Blogger |
| `MI50_Relay_Hub/go_edge/main.go` | **Go High-Speed SSE Edge Proxy (`:8000`):** stream token trực tiếp từ `llama-server (:1234)` không qua poll Python + giữ `: keepalive` 3s/15s chống timeout 100s Cloudflare + định tuyến thông minh **Auto Code Mode** (không chiếm `tools` của DeepSeek Harness) | Tự build khi chạy `08_auto_vram_setup.sh` hoặc `UPDATE_NHANH.py` |
| `MI50_CodeMode/codemode_server.py` | **Code Mode Middleware (`:8090` Proxy + `:8091` Deno Sandbox Orchestrator):** 4 chiến lược (`auto`, `two_step`, `direct_sdk`, `direct_return`), tiêm API key bí mật nội bộ, chặn traversal/redirect, cô lập `--allow-net=127.0.0.1:8090 --no-check` | Cài bằng `bash ~/Run_LLM_ON_MI50/MI50_CodeMode/install_codemode.sh` (`mi50-codemode.service`) |
| `MI50_Relay_Hub/ubuntu_agent.py` | Agent trên Ubuntu kết nối outbound tới `relay_server.py`, điều phối GPU MI50 & Auto-VRAM | Chạy cùng `relay_server.py` |
| `MI50_Relay_Hub/01_start_secure_public_hub.sh` | Bật 1 chạm: `relay_server.py` + `ubuntu_agent.py` + `cloudflared --protocol http2` | Bật truy cập từ xa qua Internet |
| `MI50_Relay_Hub/02_stop_public_hub.sh` | Tắt toàn bộ Cloudflare Tunnel, Agent và Relay Hub | Dừng truy cập từ xa |
| `MI50_Relay_Hub/MI50_Blogger_App.html` | Giao diện 1 file HTML/JS/CSS chạy local hoặc dán lên Blogger (`Pages` → `HTML View`) | Dùng trên Blog hoặc trình duyệt |
