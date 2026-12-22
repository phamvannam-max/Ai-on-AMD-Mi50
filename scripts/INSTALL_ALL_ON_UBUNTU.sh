#!/bin/bash
set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=================================================================="
echo "  CAI DAT TOAN BO HE THONG AI MI50 (GO + PYTHON) TU CON SO 0"
echo "=================================================================="
if [ -f "$SCRIPT_DIR/00_clean_old_install.sh" ]; then
  bash "$SCRIPT_DIR/00_clean_old_install.sh" || true
fi
bash "$SCRIPT_DIR/01_setup_rocm_llamacpp.sh"
bash "$SCRIPT_DIR/03_setup_services.sh"
bash "$SCRIPT_DIR/02_check_cards_and_errors.sh" || true
echo "[OK] Hoan tat cai dat! Mo trinh duyet vao http://<IP-UBUNTU>:8000"
