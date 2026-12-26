# Hướng dẫn giao Antigravity tự chạy 24h (`/goal`) tìm lỗi, thử phương án mới & báo cáo

## 1. Chuẩn bị trước khi thả chạy (mất 1 phút)
1. Bật máy chủ **Ubuntu MI50** và đảm bảo kết nối được (qua IP LAN hoặc Cloudflare SSH `ssh.<tenmien>`).
2. Trên máy **Windows** đang mở Antigravity: tắt chế độ **Sleep / Ngủ** để Agent không bị ngắt giữa chừng.
3. (Khuyến nghị) Mở Terminal trong Antigravity hoặc PowerShell, lưu sẵn mật khẩu SSH tạm vào phiên chạy (không ghi vào file):
   ```powershell
   $env:MI50_SSH_PASS = "mat_khau_ubuntu_cua_ban"
   ```
   *(Hoặc dùng `SSH online.bat` để lưu trước IP LAN / tên miền Cloudflare vào `mi50_ssh_online_local.json`.)*

---

## 2. Câu lệnh `/goal` mẫu (Copy & dán thẳng vào khung chat Antigravity)

```text
/goal Thực hiện phiên nâng cấp & tối ưu MI50 an toàn trong 24h trên dự án d:\_\ANTIGRAVITY\Run_LLM_ON_MI50 theo đúng 5 bước sau:

1. GOLDEN BACKUP TRƯỚC TIÊN (Bắt buộc):
   - Chạy `python scripts/mi50_golden_backup.py backup --remote --tag pre_24h_goal` để đóng băng toàn bộ bản đang chạy ổn định ở cả Windows và Ubuntu. Không được sửa bất cứ file nào nếu bước Backup thất bại.

2. KHÁM LỖI TOÀN HỆ THỐNG (AUTO-DOCTOR):
   - Chạy `python scripts/mi50_auto_lab.py --doctor --remote` để rà soát lỗi trên cả Windows lẫn Ubuntu (GPU, nhiệt độ, công suất <=190W, P2P, systemd, /health, shard GGUF, log crash).
   - Nếu phát hiện lỗi thật sự: tự sửa tối thiểu (surgical diff), chạy `python tests/test_mi50_core.py` xác nhận PASS rồi đẩy bản vá lên Ubuntu và kiểm tra lại `/health`.

3. BUILD & THỬ NGHIỆM CÁC PHƯƠNG ÁN TĂNG TỐC MỚI (CHẾ ĐỘ ON/OFF):
   - Giữ nguyên Mode 1 (`rocm_gfx906` Upstream) làm mặc định an toàn — TUYỆT ĐỐI KHÔNG PHÁ MODE CŨ.
   - Build thêm các nhánh tối ưu `gfx906` (`iacop` và `furnace`) qua `scripts/upgrade_llama_cpp_gfx906.sh all`.
   - Chạy `python scripts/mi50_auto_lab.py --run-lab --remote` để đo thực tế `pp512` và `tg128` (tok/s) của tất cả phương án (Upstream baseline, `--no-mmap`, KV `q8_0/f16`, `split-mode row`, Fork `iacopPBK`, Fork `Furnace`, `GPU_MAX_HW_QUEUES=2`, cùng các ý tưởng tối ưu mới cho MI50 HBM2).
   - Chỉ giữ lại các phương án **thắng baseline rõ ràng & ổn định** dưới dạng công tắc **ON/OFF** trên Web Console (`relay_server.py` + `ubuntu_agent.py`). Phương án nào lỗi hoặc chậm hơn thì bỏ qua và tự khôi phục về Golden Backup bằng `python scripts/mi50_golden_backup.py restore --remote`.

4. RÀNG BUỘC AN TOÀN CỨNG (KHÔNG ĐƯỢC VI PHẠM):
   - Power cap tuyệt đối <= 190W/card; dừng ngay thí nghiệm nếu nhiệt độ GPU >= 82°C.
   - Cấm thêm `pci=realloc` vào GRUB, cấm tắt `display-manager`, cấm chạy `pkill -f llama-server`, cấm xóa model `.gguf` hay `ac.db`, cấm để lộ mật khẩu/domain cá nhân vào gói GitHub.

5. KIỂM CHỨNG CUỐI & BÁO CÁO:
   - Chạy `python scripts/mi50_golden_backup.py verify --remote` và `python scripts/build_release_packages.py`.
   - Tổng hợp toàn bộ kết quả (lỗi đã sửa, bảng so sánh `tok/s` từng phương án, phương án nào đã giữ lại làm Mode ON/OFF, phương án nào loại bỏ vì sao) vào `MI50_LAB_REPORT_24H.md` và báo cáo ngắn gọn cho tôi.
```

---

## 3. Lệnh khôi phục khẩn cấp 1 chạm (nếu bất cứ lúc nào muốn quay về bản cũ)
```powershell
python d:\_\ANTIGRAVITY\Run_LLM_ON_MI50\scripts\mi50_golden_backup.py restore --remote
```
