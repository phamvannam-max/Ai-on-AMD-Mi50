# Hướng Dẫn Chi Tiết: Cài Đặt, Check Lỗi & Chạy Mọi Model AI Trên AMD MI50 (Ubuntu 22.04)

Thư mục `Run_LLM_ON_MI50` đóng gói toàn bộ quy trình chuẩn từ con số 0 để biến máy chủ Ubuntu gắn **1–3 card AMD Radeon Instinct MI50 (`gfx906`)** thành máy chủ AI Local tốc độ cao (~115 token/s với model 20B MoE), hỗ trợ sẵn cho **DeepSeek Harness**, **Hermes**, **Cursor/Cline**, **Open WebUI** và mọi thiết bị trong mạng LAN.

---

## 1. Danh sách file trong thư mục
| File | Chức năng |
| :--- | :--- |
| `01_setup_driver_rocm_mi50.sh` | Cài đặt 1 chạm: chống lỗi rớt card `AER` trên main X99, cài chuẩn **ROCm 6.3 (`--no-dkms`)**, biên dịch `llama.cpp` riêng cho `AMDGPU_TARGETS=gfx906`, nạp `nct6775`, mở cổng `1234–1239`. *(Giới hạn chuẩn: `190W/card`)* |
| `02_check_cards_and_errors.sh` | Kiểm tra toàn diện 5 bước: tham số kernel, số card & băng thông từng khe PCIe (`x16/x4/x0`), VBIOS, VRAM, nhiệt độ, lỗi `AER/dmesg`, `rocm-smi`. |
| `03_run_any_model.py` | Ứng dụng Python (dòng lệnh) chạy **bất kỳ file `.gguf` nào**, cài chạy ngầm `systemd`. |
| `04_web_dashboard.py` | **Giao diện Web Dashboard (`http://<IP>:8888`)**: xem trực tiếp thanh VRAM/nhiệt độ từng card MI50, chọn hoặc dán đường dẫn model `.gguf`, bấm chạy 1 nút và copy link kết nối sang app khác. |
| `05_mi50_fan_control.py` | Điều khiển quạt PWM trên main X99 theo **Edge / Junction / HBM2** + **tải GPU/Watt** (`32%`–`100%`), mặc định **`190W/card`** khi mát và **tự hạ `190W → 150W → 120W`** riêng từng card khi quá nhiệt. |
| `06_split_vram_runner.py` | Đo băng thông PCIe và tự tính `--tensor-split` theo `%` VRAM trống của từng card. |
| `08_auto_vram_setup.sh` | Tự quét số card MI50 hiện có (`2`, `3` hoặc `N` card), tự tính bảng trọng số `-ngl` & `Context Window`, cài service Fan + Go Edge Proxy (`MI50_Relay_Hub/go_edge`) + Relay Hub + Agent + Guardian. |
| `09_mi50_boot_guardian.py` | Chương trình tự động bảo vệ khi tắt máy (`mi50-shutdown-clean`), phục hồi rescan/rebind card mỗi lần khởi động (`mi50-boot-guardian`), tắt `ASPM L1` qua `setpci`, cân bằng `PCIe x4`, khóa chuẩn **`190W/card`** và cấu hình GRUB/`initramfs`. |
| `CLEAN_OLD_MI50_SETUP.sh` | Dọn sạch cài đặt/service dự án cũ không liên quan (`mi50-ai`, `lms`, `04_web_dashboard`, `translator`, `pci=realloc`), giữ nguyên model `.gguf`, `secrets` và `~/.mi50_api_tokens.txt`. |
| `INSTALL_ALL_ON_UBUNTU.sh` | Trình cài 1 lệnh từ con số 0 cho máy Ubuntu mới (gộp `CLEAN` + `01` + `08` + `09` + `02`). |
| `DEPLOY_TO_UBUNTU.bat` | Chạy trên Windows để đẩy code sang Ubuntu và chọn `[4]` (cài toàn bộ từ đầu) hoặc `[1]` (cập nhật dịch vụ). |

---

## 2. Cài đặt 1 chạm từ con số 0 (Khuyên dùng)

### Cách A: Từ Windows (cùng mạng LAN với Ubuntu)
Chạy [DEPLOY_TO_UBUNTU.bat](file:///D:/_/ANTIGRAVITY/Run_LLM_ON_MI50/DEPLOY_TO_UBUNTU.bat), nhập IP/User/Pass Ubuntu rồi chọn:
- **`[4]`** nếu là máy Ubuntu **mới tinh** (cài ROCm 6.3 + build `llama.cpp` `gfx906` + Auto-VRAM + Fan + Boot Guardian + kiểm tra card).
- **`[1]`** nếu chỉ cần cập nhật app/service.

### Cách B: Chạy thẳng trên Terminal Ubuntu
```bash
cd ~/Run_LLM_ON_MI50
chmod +x *.sh *.py MI50_Relay_Hub/*.sh MI50_Relay_Hub/*.py
bash ./INSTALL_ALL_ON_UBUNTU.sh
```
> **Lưu ý:** Sau lần đầu cài ROCm hoặc cập nhật GRUB/`initramfs`, hãy chạy **`sudo poweroff`**, chờ 10 giây rồi bật máy lại 1 lần. Khi gắn thêm card MI50 mới, chỉ cần bật máy và chạy `python3 ~/Run_LLM_ON_MI50/MI50_Relay_Hub/ubuntu_agent.py --print-plan` để xem cấu hình mới.

### Bảng giải thích: Vì sao phải cài đủ từng thành phần?
1. **ROCm 6.3 (`--no-dkms`) + Build `llama.cpp` riêng `gfx906` (`01_setup_driver_rocm_mi50.sh`):** Dùng `--no-dkms` để giữ nguyên kernel `amdgpu` gốc của Ubuntu 22.04 (ổn định hơn ROCm 6.4+ với Vega 20). Build kèm `-DGGML_HIP=ON -DAMDGPU_TARGETS=gfx906` để tránh build nhầm CPU-only.
2. **GRUB + Boot Guardian (`09_mi50_boot_guardian.py`):** Main X99 rất dễ mất card sau warm `reboot`, dính lỗi `AER`, hoặc treo mã `B2`. Tham số `pcie_aspm=off amdgpu.runpm=0 amdgpu.aspm=0 amdgpu.bapm=0 iommu=pt reboot=cold,pci` + khóa `D3cold` + tắt `ASPM L1` qua `setpci` giữ đủ card sau mỗi lần mở máy, đồng thời đặt trần công suất chuẩn **`190W / card`** (trần vật lý VBIOS `190W`, cấm ép vượt `190W`).
3. **Quạt PWM + Hạ nhiệt động `190W → 150W → 120W` (`05_mi50_fan_control.py`):** MI50 là card server không có quạt tích hợp (Junction tối đa `99°C`, HBM2 `crit=94°C`). Dịch vụ đọc `Edge/Junction/HBM2` và tải GPU/Watt để tăng quạt đón đầu; chạy đủ **`190W`** khi mát và tự hạ xuống **`150W`** (`Junction >= 82°C`) → **`120W`** (`Junction >= 88°C`) rồi tự phục hồi `190W` khi nguội.

---

## 3. Cài đặt Driver ROCm `gfx906` & Engine (Làm 1 lần cho máy mới)

Trên Ubuntu (qua SSH), chạy:
```bash
cd ~/Run_LLM_ON_MI50
chmod +x *.sh *.py
./01_setup_driver_rocm_mi50.sh
```
> **Lưu ý:** Nếu đây là lần đầu cài ROCm hoặc mới cập nhật GRUB, chạy **`sudo reboot`** 1 lần sau khi script báo xong.

---

## 4. Kiểm tra Card, Khe PCIe & Bắt Lỗi Phần Cứng

Chạy script kiểm tra:
```bash
cd ~/Run_LLM_ON_MI50
./02_check_cards_and_errors.sh
```

### Cách đọc nhanh kết quả & xử lý sự cố thường gặp trên Main X99:
1. **Khe PCIe báo `Do rong: x0` hoặc thiếu khe `00:02.0`:**
   - Card ở khe đó chưa có điện hoặc lỏng chân PCIe/riser. Cần `sudo poweroff`, rút/cắm chặt lại dây nguồn 8-pin và chân khe PCIe.
2. **Main X99 treo mã `B2` lúc bật máy:**
   - Tắt nguồn, rút tạm 1 card vào BIOS kiểm tra: **Above 4G Decoding = Enabled**, **CSM Support = Disabled** (hoặc Video OpROM = `UEFI`).
   - Thử cắm lẻ từng card vào khe chính để loại trừ card lỗi hoặc dây nguồn sụt áp.
3. **Bị lỗi `AER: Uncorrectable (Fatal)` làm rớt card sau khi boot:**
   - Kiểm tra `[BUOC 1/5]` phải có đủ: `pcie_aspm=off amdgpu.runpm=0 amdgpu.aspm=0 iommu=pt`. (Script `01` tự thêm giúp bạn).
4. **Card MI50 quá nóng (> 85–90°C):**
   - MI50 là card server không có quạt tích hợp — bắt buộc phải gắn quạt thổi trực tiếp qua khe tản nhiệt nhôm của card.

---

## 5. Cách Chạy Bất Kỳ Model AI Nào (`.gguf`)

Mở ứng dụng quản lý Python:
```bash
python3 ~/Run_LLM_ON_MI50/03_run_any_model.py
```

- **Tải thêm model mới bất kỳ:**
  1. Lên **HuggingFace** tìm tên model kèm **`GGUF`** (ví dụ `Qwen`, `DeepSeek-R1`, `Gemma`, `Llama`...).
  2. Chuột phải vào file `.gguf` → **Copy link address**.
  3. Trong menu Python, chọn **`[2]`** và dán link vào (tự lưu vào `~/models/`).
- **Chạy model:** Chọn **`[1]`** (chạy ngay) hoặc **`[3]`** (tự khởi động cùng máy qua `systemd`).

### Bảng chọn kích thước model theo số card MI50 16GB:
| Số card | Tổng VRAM | Model phù hợp (chạy 100% trên GPU với `-ngl 99`) |
| :--- | :--- | :--- |
| **1 card** | 16 GB | **7B–14B** (`Q4_K_M`/`Q8_0`), hoặc **20B–24B** (`Q4_K_S`/`IQ4_XS`) |
| **2 card** | 32 GB | **27B–32B** (`Q4_K_M` ~19 GB, `Q6_K` ~25 GB, `Q8_0` ~28 GB) |
| **3 card** | 48 GB | **70B–72B** (`IQ4_XS`/`Q4_K_M` ~38–42 GB), hoặc **32B `Q8_0`** kèm context 48K |

*(Mẹo: Nếu chạy model nặng hơn VRAM đang có, hạ `-ngl` từ `99` xuống khoảng `20–30` để chia bớt sang RAM hệ thống, và chọn KV Cache `q4_0`).*

---

## 6. Kết nối từ DeepSeek Harness / Hermes / Máy tính cá nhân

Trong phần cài đặt Provider / Custom Model API của **DeepSeek Harness**, **Hermes**, **Cursor**, **Cline**, hoặc **Open WebUI**, điền:
- **API Protocol:** `OpenAI Chat Completions`
- **Base URL:** `http://<IP_UBUNTU>:1234/v1` *(xem IP ngay ở dòng đầu tiên của `03_run_any_model.py`)*
- **API Key:** tạo và copy từ **Danh sách API Key (.txt)** trên Web Control / Gateway (`~/.mi50_api_tokens.txt`)
- **Model ID:** tên file `.gguf` đang chạy (ví dụ `gpt-oss-20b-Q4_K_S.gguf`)
- **Lưu ý cho DeepSeek Harness:** Nên chọn Context Size **`98304` (`96K`)** trên server (hoặc xem sẵn thông số đồng bộ tại **Mục 4 trên Web Hub `ai.tenmiencuaban.com`**) và đặt **`contextWindow: 98304`**, **`maxTokens: 8192`** (tối đa `16000`), vì plugin `compaction-basic` mặc định giữ `65536` `headroomTokens` (nếu khai báo `contextWindow <= 65536` sẽ báo lỗi `leaving no pressure budget`).
