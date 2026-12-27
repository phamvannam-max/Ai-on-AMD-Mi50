#!/bin/bash
# ==============================================================================
# CLEAN_OLD_MI50_SETUP.sh
# Don sach cac dich vu, tien trinh va file cai dat du an cu khong con dung
# (mi50-ai, lms, 04_web_dashboard, CPU translator NLLB, Strata tam, pci=realloc)
# MA VAN GIU NGUYEN: ~/models/*.gguf, ~/.mi50_hub_secrets.env, ~/.mi50_api_tokens.txt
# ==============================================================================
set -e

FREE_LLAMA=0
if [ "${1:-}" = "--all" ] || [ "${1:-}" = "--free-llama" ]; then
  FREE_LLAMA=1
fi

echo "=================================================================="
echo "  DON SACH CAI DAT CU KHONG LIEN QUAN TREN MAY CHU UBUNTU MI50"
echo "=================================================================="

echo "[1/5] Tat & go cac systemd service cu/xung dot..."
OLD_UNITS=(
  mi50-ai.service
  llm-model.service
  mi50fan.service
  mi50-public-hub.service
  mi50-translator.service
  mi50-qwen-cpu.service
  mi50-dashboard.service
  mi50-hw-ctrl.service
  mi50-gateway.service
  mi50-power-cap.service
)
for u in "${OLD_UNITS[@]}"; do
  sudo systemctl disable --now "$u" 2>/dev/null || true
done
sudo systemctl mask mi50-ai.service llm-model.service mi50fan.service mi50-public-hub.service mi50-power-cap.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/mi50-translator.service \
           /etc/systemd/system/mi50-qwen-cpu.service \
           /etc/systemd/system/mi50-dashboard.service

echo "[2/5] Dung tien trinh cu (LM Studio / web dashboard cu / container tam)..."
lms unload --all 2>/dev/null || true
lms daemon down 2>/dev/null || true
pkill -9 -x llmster 2>/dev/null || true
pkill -9 -x lm-studio 2>/dev/null || true
pkill -9 -f '/\.lmstudio/bin/' 2>/dev/null || true
pkill -9 -f '/[0]4_web_dashboard\.py' 2>/dev/null || true
if command -v docker >/dev/null 2>&1; then
  docker rm -f strata-mi50 2>/dev/null || true
fi
sudo fuser -k 8888/tcp 8090/tcp 2>/dev/null || true
if [ "$FREE_LLAMA" -eq 1 ]; then
  pkill -9 -x llama-server 2>/dev/null || true
  sudo fuser -k 1234/tcp 2>/dev/null || true
fi

echo "[3/5] Xoa thu muc/file rac tu cac phien ban cu (giu nguyen .gguf & secrets)..."
rm -rf "$HOME/mi50_cpu_translator_venv" \
       "$HOME/models/nllb"* \
       "$HOME/.cache/huggingface/hub/models--facebook--nllb"* \
       "$HOME/.mi50_translator_cfg.json" \
       "$HOME/Run_LLM_ON_MI50/11_setup_strata_mi50.sh" \
       "$HOME/.mi50_engine_mode.json" \
       "$HOME/strata_server.log" \
       "$HOME/strata_data" \
       /tmp/mi50_setup.log 2>/dev/null || true
truncate -s 0 "$HOME/mi50_relay_hub.log" "$HOME/mi50_ubuntu_agent.log" 2>/dev/null || true

echo "[4/5] Kiem tra GRUB loai bo co loi pci=realloc neu con sot..."
if [ -f /etc/default/grub ] && grep -q 'pci=realloc' /etc/default/grub; then
  sudo sed -i 's/\bpci=realloc\b//g; s/  */ /g' /etc/default/grub
  sudo update-grub || true
fi

echo "[5/5] Tai lai danh sach systemd daemon..."
sudo systemctl daemon-reload
echo "[OK] Da don sach xong cac cai dat cu khong lien quan!"
