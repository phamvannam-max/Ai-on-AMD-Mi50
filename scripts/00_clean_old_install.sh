#!/bin/bash
# ==============================================================================
# 00_clean_old_install.sh
# Don sach dich vu/file cai dat du an cu truoc khi trien khai he Go+Python
# Giu nguyen: ~/models/*.gguf, ~/.mi50_gateway_auth.env, ~/.mi50_api_tokens.txt
# ==============================================================================
set -e

echo "-> [Cleanup] Dang don cac dich vu & file cu khong con dung..."
OLD_UNITS=(
  mi50-ai.service
  llm-model.service
  mi50fan.service
  mi50-public-hub.service
  mi50-translator.service
  mi50-qwen-cpu.service
  mi50-dashboard.service
  mi50-relay-hub.service
  mi50-ubuntu-agent.service
)
for u in "${OLD_UNITS[@]}"; do
  sudo systemctl disable --now "$u" 2>/dev/null || true
done
sudo systemctl mask mi50-ai.service llm-model.service mi50fan.service mi50-public-hub.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/mi50-translator.service \
           /etc/systemd/system/mi50-qwen-cpu.service \
           /etc/systemd/system/mi50-dashboard.service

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

rm -rf "$HOME/mi50_cpu_translator_venv" \
       "$HOME/models/nllb"* \
       "$HOME/.cache/huggingface/hub/models--facebook--nllb"* \
       "$HOME/.mi50_translator_cfg.json" \
       "$HOME/.mi50_engine_mode.json" \
       "$HOME/strata_server.log" \
       "$HOME/strata_data" \
       "$HOME/mi50_relay_only.sh" \
       "$HOME/mi50_agent_only.sh" 2>/dev/null || true

if [ -f /etc/default/grub ] && grep -q 'pci=realloc' /etc/default/grub; then
  sudo sed -i 's/\bpci=realloc\b//g; s/  */ /g' /etc/default/grub
  sudo update-grub || true
fi

sudo systemctl daemon-reload
echo "[OK] Da don sach cai dat cu, giu nguyen kho model .gguf va cau hinh API/Auth!"
