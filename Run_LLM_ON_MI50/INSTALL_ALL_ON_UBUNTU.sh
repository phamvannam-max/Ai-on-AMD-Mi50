#!/bin/bash
set -e
# ==============================================================================
# INSTALL_ALL_ON_UBUNTU.sh — Cai dat tron goi AI Local MI50 tu con so 0
# - CACH DUNG : cd ~/Run_LLM_ON_MI50 && bash ./INSTALL_ALL_ON_UBUNTU.sh
#   (hoac tren Windows chay DEPLOY_TO_UBUNTU.bat -> chon [4])
# - GOM 3 BUOC & VI SAO:
#   [1] 01_setup_driver_rocm_mi50.sh : Cai ROCm 6.3 (--no-dkms) + build llama.cpp
#       cho gfx906 + GRUB chong AER/treo reboot (mac dinh 190W/card, bao ve nhiet <=190W).
#   [2] 08_auto_vram_setup.sh        : Cai Fan + giam cong suat dong khi nong
#       (05_mi50_fan_control.py), Boot Guardian (09), Hub (:8000) & Agent.
#   [3] 02_check_cards_and_errors.sh : Kiem tra x16/x4, VRAM, RAS & GRUB.
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/*.py "$SCRIPT_DIR"/MI50_Relay_Hub/*.sh "$SCRIPT_DIR"/MI50_Relay_Hub/*.py 2>/dev/null || true

if [ -f "$SCRIPT_DIR/CLEAN_OLD_MI50_SETUP.sh" ]; then
  bash "$SCRIPT_DIR/CLEAN_OLD_MI50_SETUP.sh" || true
fi

echo "=================================================================="
echo "  CAI DAT TOAN BO HE THONG AI LOCAL AMD MI50 TU CON SO 0"
echo "=================================================================="

LLAMA_BIN="$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server"
NEED_BUILD=0
if [ ! -x "$LLAMA_BIN" ] || ! command -v hipcc >/dev/null 2>&1; then
  NEED_BUILD=1
elif [ -f "$HOME/mi50_rocm_engine/llama.cpp/build/CMakeCache.txt" ] && ! grep -q "GGML_HIP:BOOL=ON" "$HOME/mi50_rocm_engine/llama.cpp/build/CMakeCache.txt"; then
  echo "[!] Phat hien llama.cpp dang build CPU-only -> se build lai ROCm HIP gfx906!"
  NEED_BUILD=1
fi

if [ "$NEED_BUILD" -eq 1 ]; then
  echo ""
  echo ">>> [BUOC 1/3] Cai dat ROCm 6.3 + Bien dich llama.cpp (gfx906)..."
  bash "$SCRIPT_DIR/01_setup_driver_rocm_mi50.sh"
else
  echo ">>> [BUOC 1/3] Da co san ROCm 6.3 + llama-server HIP gfx906 (bo qua buoc build)."
fi

echo ""
echo ">>> [BUOC 2/3] Cai Auto-VRAM N card, Fan PWM, Go+Python Hub (:8000) & Boot Guardian..."
bash "$SCRIPT_DIR/08_auto_vram_setup.sh"

echo ""
echo ">>> [BUOC 3/3] Kiem tra toan dien card MI50, khe PCIe & Boot Guardian..."
bash "$SCRIPT_DIR/02_check_cards_and_errors.sh" || true
python3 "$SCRIPT_DIR/09_mi50_boot_guardian.py" --status || true

echo ""
echo "=================================================================="
echo "  [HOAN TAT] He thong MI50 AI Local da san sang!"
echo "  - Neu day la lan dau cai ROCm/GRUB: hay chay 'sudo poweroff' 10s roi bat lai."
echo "  - Khi gan them card MI50 moi: bat may va chay:"
echo "      python3 $SCRIPT_DIR/MI50_Relay_Hub/ubuntu_agent.py --print-plan"
echo "=================================================================="
