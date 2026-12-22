#!/bin/bash
set -e
# ==============================================================================
# 01_setup_rocm_llamacpp.sh - Cai ROCm 6.3 (--no-dkms), llama.cpp (gfx906) & Go
# ==============================================================================

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi
OS_ID="ubuntu"
OS_CODE="jammy"
if [ -r /etc/os-release ]; then
  . /etc/os-release
  OS_ID="${ID:-ubuntu}"
  OS_CODE="${VERSION_CODENAME:-jammy}"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ_ROOT="$(dirname "$SCRIPT_DIR")"

echo "[1/5] Cai dat goi he thong ($OS_ID $OS_CODE), Python3, lm-sensors & Go..."
$SUDO apt-get update
DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y wget curl git cmake build-essential pkg-config \
  libcurl4-openssl-dev python3 psmisc lm-sensors golang-go sudo

echo "[2/5] Cau hinh GRUB, modprobe amdgpu & nct6775 cho Main X99..."
if [ -f "$PROJ_ROOT/python_ctrl/09_mi50_boot_guardian.py" ]; then
  $SUDO python3 "$PROJ_ROOT/python_ctrl/09_mi50_boot_guardian.py" --install || true
fi
echo "nct6775" | $SUDO tee /etc/modules-load.d/mi50-fan.conf >/dev/null
$SUDO modprobe nct6775 || true

echo "[3/5] Cai dat ROCm chuan cho AMD MI50 gfx906 (giu nguyen kernel driver)..."
if command -v hipcc >/dev/null 2>&1 && (command -v rocm-smi >/dev/null 2>&1 || command -v rocminfo >/dev/null 2>&1); then
  echo "-> Da co san hipcc & ROCm."
elif [ "$OS_ID" = "debian" ] && apt-cache show hipcc >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y hipcc rocminfo libhipblas-dev librocblas-dev || true
else
  ROCM_CODE="jammy"
  [ "$OS_ID" = "ubuntu" ] && [ "$OS_CODE" = "noble" ] && ROCM_CODE="noble"
  cd /tmp
  wget -O amdgpu-install_6.3.deb "https://repo.radeon.com/amdgpu-install/6.3/ubuntu/${ROCM_CODE}/amdgpu-install_6.3.60300-1_all.deb"
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y --allow-downgrades ./amdgpu-install_6.3.deb
  $SUDO apt-get update
  DEBIAN_FRONTEND=noninteractive $SUDO amdgpu-install -y --usecase=rocm,hip --no-dkms
fi
$SUDO usermod -a -G render,video "$USER" 2>/dev/null || true

if ! grep -q "HSA_OVERRIDE_GFX_VERSION=9.0.6" ~/.bashrc; then
  cat <<'ENVEOF' >> ~/.bashrc
export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6
ENVEOF
fi

echo "[4/5] Tai & bien dich llama.cpp (-DGGML_HIP=ON -DAMDGPU_TARGETS=gfx906)..."
export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6

mkdir -p ~/mi50_rocm_engine ~/models
cd ~/mi50_rocm_engine
if [ ! -d "llama.cpp" ]; then
  git clone https://github.com/ggml-org/llama.cpp.git
else
  cd llama.cpp && git pull && cd ..
fi
cd llama.cpp
if [ -d "build" ] && ! grep -q "GGML_HIP:BOOL=ON" build/CMakeCache.txt 2>/dev/null; then
  rm -rf build
fi
HIPCXX="$(hipconfig -l)/clang" HIP_PATH="$(hipconfig -R)" cmake -S . -B build \
  -DGGML_HIP=ON -DAMDGPU_TARGETS=gfx906 -DGGML_HIP_GRAPHS=ON -DCMAKE_BUILD_TYPE=Release
cmake --build build --config Release -j "$(nproc)" --target llama-server llama-cli

echo "[5/5] Mo cong mang LAN 1234 & 8000 (neu bat ufw)..."
if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow 8000/tcp comment "MI50 Go Web & API Gateway"
  sudo ufw allow 1234/tcp comment "MI50 llama-server direct"
fi
echo "[OK] Hoan tat buoc 1! Hay reboot/poweroff 1 lan neu vua cap nhat GRUB/ROCm."
