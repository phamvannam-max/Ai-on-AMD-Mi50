#!/bin/bash
set -e
# ==============================================================================
# 01_setup_driver_rocm_mi50.sh
# - DUNG DE LAM GI : Cai GRUB/modprobe chong rot card PCIe tren main X99, cai
#                    ROCm 6.3 (--no-dkms), bien dich llama.cpp cho gfx906, nap
#                    module quat nct6775 va bat 05_mi50_fan_control.py.
# - CACH CAI       : Chay tren Ubuntu bang user thuong: ./01_setup_driver_rocm_mi50.sh
#                    (hoac chay tron goi qua ./INSTALL_ALL_ON_UBUNTU.sh).
# - VI SAO CAN     :
#   1) --no-dkms giu nguyen amdgpu kernel driver goc cua Ubuntu 22.04, tranh
#      xung dot ROCm 6.4+ voi Vega 20 (gfx906).
#   2) Card MI50 / Pro VII (D1640700) tran vat ly 190W/card: dat mac dinh 190W/card
#      khi mat, tuyet doi khong ep vuot 190W/card khi nang cap driver.
#   3) MI50 khong co quat san, bat buoc chay mi50-fan.service (vua tang quat
#      theo Edge/Junction/HBM2, vua ha nhiet dong 190W->150W->120W khi nong).
# ==============================================================================

OS_ID="ubuntu"
OS_CODE="jammy"
if [ -r /etc/os-release ]; then
  . /etc/os-release
  OS_ID="${ID:-ubuntu}"
  OS_CODE="${VERSION_CODENAME:-jammy}"
fi

echo "=========================================================="
echo "  [1] CAI DAT DRIVER ROCm 6.3 & ENGINE MI50 (gfx906)"
echo "  He dieu hanh: ${OS_ID} (${OS_CODE})"
echo "  [LUU Y PHAN CUNG] Card MI50 (D1640700) mac dinh 190W/card (tran VBIOS 190W)"
echo "  Khi nong qua nguong, mi50-fan tu ha 190W -> 150W -> 120W de bao ve card!"
echo "=========================================================="

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi

echo "[1/5] Cai dat goi he thong & Python3..."
$SUDO apt-get update
$SUDO apt-get install -y wget curl git cmake build-essential pkg-config \
  libcurl4-openssl-dev python3 psmisc mesa-vulkan-drivers vulkan-tools lm-sensors sudo

echo "[2/5] Cau hinh GRUB & modprobe chong rot card PCIe AER / treo reboot tren main X99..."
SCRIPT_DIR_SETUP="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$SCRIPT_DIR_SETUP/09_mi50_boot_guardian.py" ]; then
  $SUDO python3 "$SCRIPT_DIR_SETUP/09_mi50_boot_guardian.py" --install || true
  NEED_REBOOT=1
elif [ -f /etc/default/grub ] && ! grep -q "reboot=cold,pci" /etc/default/grub; then
  $SUDO cp -n /etc/default/grub /etc/default/grub.bak_mi50
  $SUDO sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT="\([^"]*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 pcie_aspm=off amdgpu.runpm=0 amdgpu.aspm=0 amdgpu.bapm=0 amdgpu.gpu_recovery=1 iommu=pt reboot=cold,pci"/' /etc/default/grub
  $SUDO update-grub || true
  echo "options amdgpu runpm=0 aspm=0 bapm=0 gpu_recovery=1" | $SUDO tee /etc/modprobe.d/amdgpu-mi50.conf >/dev/null
  $SUDO update-initramfs -u || true
  NEED_REBOOT=1
  echo "-> Da them tham so chong AER & reboot=cold,pci vao GRUB."
else
  echo "-> GRUB da co san tham so chong AER & treo reboot."
fi

echo "[3/5] Cai dat ROCm cho gfx906 (giu nguyen kernel driver)..."
if command -v hipcc >/dev/null 2>&1 && (command -v rocm-smi >/dev/null 2>&1 || command -v rocminfo >/dev/null 2>&1); then
  echo "-> Da co san hipcc & ROCm."
elif [ "$OS_ID" = "debian" ] && apt-cache show hipcc >/dev/null 2>&1; then
  echo "-> Phat hien Debian co san goi ROCm/HIP -> cai dat truc tiep qua apt..."
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y hipcc rocminfo libhipblas-dev librocblas-dev || true
  NEED_REBOOT=1
else
  $SUDO rm -f /etc/apt/sources.list.d/rocm*.list /etc/apt/sources.list.d/amdgpu*.list
  $SUDO apt-get purge -y "rocm*" "hip*" "hsa-rocr*" "rocminfo" 2>/dev/null || true
  $SUDO apt-get autoremove -y
  cd /tmp
  ROCM_CODE="jammy"
  if [ "$OS_ID" = "ubuntu" ] && [ "$OS_CODE" = "noble" ]; then
    ROCM_CODE="noble"
  fi
  wget -O amdgpu-install_6.3.deb "https://repo.radeon.com/amdgpu-install/6.3/ubuntu/${ROCM_CODE}/amdgpu-install_6.3.60300-1_all.deb"
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y --allow-downgrades ./amdgpu-install_6.3.deb
  $SUDO apt-get update
  DEBIAN_FRONTEND=noninteractive $SUDO amdgpu-install -y --usecase=rocm,hip --no-dkms
  NEED_REBOOT=1
fi

$SUDO usermod -a -G render,video "$USER" 2>/dev/null || true

if ! grep -q "HSA_OVERRIDE_GFX_VERSION=9.0.6" ~/.bashrc; then
  cat <<'ENVEOF' >> ~/.bashrc

# === AMD MI50 (gfx906) ROCm Environment ===
export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6
ENVEOF
fi

echo "[4/5] Tai & bien dich llama.cpp cho AMD MI50 (gfx906)..."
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
  echo "-> Xoa thu muc build cu khong co GPU offload de bien dich lai ROCm HIP..."
  rm -rf build
fi
HIPCXX="$(hipconfig -l)/clang" HIP_PATH="$(hipconfig -R)" \
cmake -S . -B build \
  -DGGML_HIP=ON \
  -DAMDGPU_TARGETS=gfx906 \
  -DGGML_HIP_GRAPHS=ON \
  -DCMAKE_BUILD_TYPE=Release
cmake --build build --config Release -j "$(nproc)"

echo "[5/5] Mo cong Firewall 1234-1239 & cai dich vu quat thong minh MI50..."
$SUDO ufw allow 1234:1239/tcp 2>/dev/null || true
$SUDO modprobe nct6775 2>/dev/null || $SUDO modprobe it87 2>/dev/null || true
echo -e "nct6775" | $SUDO tee /etc/modules-load.d/mi50-fan.conf >/dev/null || true
if [ -f "$SCRIPT_DIR_SETUP/05_mi50_fan_control.py" ]; then
  $SUDO tee /etc/systemd/system/mi50-fan.service >/dev/null <<EOF
[Unit]
Description=AMD MI50 Smart Fan Control (Load + Power + Edge/Junction/HBM2)
After=multi-user.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u $SCRIPT_DIR_SETUP/05_mi50_fan_control.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now mi50-fan.service || true
  $SUDO systemctl restart mi50-fan.service || true
fi

echo "=========================================================="
echo "  CAI DAT HOAN TAT!"
if [ "${NEED_REBOOT:-0}" -eq 1 ]; then
  echo "  [QUAN TRONG] Hay chay 'sudo reboot' 1 lan de nhan driver & GRUB."
fi
echo "  Buoc tiep theo:"
echo "    - Check card & loi : ./02_check_cards_and_errors.sh"
echo "    - Xem ke hoach VRAM: python3 ./MI50_Relay_Hub/ubuntu_agent.py --print-plan"
echo "=========================================================="
