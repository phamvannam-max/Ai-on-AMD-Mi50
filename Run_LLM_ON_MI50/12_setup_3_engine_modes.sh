#!/bin/bash
set -e
# ==============================================================================
# 12_setup_3_engine_modes.sh
# Cai dat song song 3 che do tang toc cho AMD Instinct MI50 (gfx906):
#   1) rocm_gfx906 : Fork llama.cpp toi uu rieng cho gfx906 (MMVQ/DPP FlashAttn)
#   2) vllm_tp     : Container Docker vLLM gfx906 ho tro Tensor Parallel (TP=2/3)
#   3) vulkan      : llama.cpp backend Vulkan (Mesa RADV) du phong chong crash KFD
#   5) hbm_v2      : MI50 HBM2-First v2 (Rust + HIP Q4_0 Batch=1, tuy chon)
#
# Cach dung tren Ubuntu:
#   bash ./12_setup_3_engine_modes.sh           # Cai tat ca (1 + 3 + kiem tra Docker 2)
#   bash ./12_setup_3_engine_modes.sh --gfx906  # Chi build Mode 1 (ROCm gfx906)
#   bash ./12_setup_3_engine_modes.sh --vllm    # Chi tai Docker image Mode 2 (vLLM TP)
#   bash ./12_setup_3_engine_modes.sh --vulkan  # Chi build Mode 3 (Vulkan RADV)
#   bash ./12_setup_3_engine_modes.sh --hbm-v2  # Chi build Mode 5 (HBM2-First v2)
# ==============================================================================

DO_GFX906=0
DO_VLLM=0
DO_VULKAN=0
DO_HBM_V2=0
if [ "$#" -eq 0 ] || [ "$1" = "--all" ]; then
  DO_GFX906=1; DO_VULKAN=1; DO_VLLM=1
else
  for arg in "$@"; do
    case "$arg" in
      --gfx906) DO_GFX906=1 ;;
      --vllm)   DO_VLLM=1 ;;
      --vulkan) DO_VULKAN=1 ;;
      --hbm-v2) DO_HBM_V2=1 ;;
      -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    esac
  done
fi

SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6

ENGINE_ROOT="$HOME/mi50_rocm_engine"
mkdir -p "$ENGINE_ROOT"

if [ "$DO_GFX906" -eq 1 ]; then
  echo "=========================================================="
  echo "  [MODE 1] Build llama.cpp toi uu gfx906 (ROCm HIP + Graphs)"
  echo "=========================================================="
  GFX_DIR="$ENGINE_ROOT/llama.cpp-gfx906"
  if [ ! -d "$GFX_DIR/.git" ]; then
    git clone --depth 1 https://github.com/iacopPBK/llama.cpp-gfx906.git "$GFX_DIR" || \
    git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$GFX_DIR"
  else
    git -C "$GFX_DIR" pull --ff-only || true
  fi
  cd "$GFX_DIR"
  if [ -d "build" ] && ! grep -q "GGML_HIP:BOOL=ON" build/CMakeCache.txt 2>/dev/null; then
    rm -rf build
  fi
  HIPCXX="$(hipconfig -l)/clang" HIP_PATH="$(hipconfig -R)" \
  cmake -S . -B build \
    -DGGML_HIP=ON \
    -DAMDGPU_TARGETS=gfx906 \
    -DCMAKE_HIP_ARCHITECTURES=gfx906 \
    -DGGML_HIP_GRAPHS=ON \
    -DCMAKE_BUILD_TYPE=Release
  cmake --build build --config Release --target llama-server -j "${BUILD_JOBS:-6}"
  echo "[OK] Mode 1 san sang: $GFX_DIR/build/bin/llama-server"
fi

if [ "$DO_VULKAN" -eq 1 ]; then
  echo "=========================================================="
  echo "  [MODE 3] Build llama.cpp backend Vulkan (Mesa RADV)"
  echo "=========================================================="
  $SUDO apt-get update -qq || true
  $SUDO apt-get install -y libvulkan-dev glslc glslang-tools mesa-vulkan-drivers vulkan-tools || true
  VK_DIR="$ENGINE_ROOT/llama.cpp-vulkan"
  if [ ! -d "$VK_DIR/.git" ]; then
    if [ -d "$ENGINE_ROOT/llama.cpp/.git" ]; then
      git clone "$ENGINE_ROOT/llama.cpp" "$VK_DIR"
    else
      git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$VK_DIR"
    fi
  else
    git -C "$VK_DIR" pull --ff-only || true
  fi
  cd "$VK_DIR"
  cmake -S . -B build \
    -DGGML_VULKAN=ON \
    -DGGML_HIP=OFF \
    -DCMAKE_BUILD_TYPE=Release
  cmake --build build --config Release --target llama-server -j "${BUILD_JOBS:-6}"
  echo "[OK] Mode 3 san sang: $VK_DIR/build/bin/llama-server"
fi

if [ "$DO_VLLM" -eq 1 ]; then
  echo "=========================================================="
  echo "  [MODE 2] Chuan bi Docker vLLM gfx906 (Tensor Parallel)"
  echo "=========================================================="
  VLLM_IMG="${MI50_VLLM_IMAGE:-nalanzeyu/vllm-gfx906:latest}"
  if ! command -v docker >/dev/null 2>&1; then
    echo "[WARN] Chua cai Docker. Cai nhanh bang: sudo apt-get install -y docker.io && sudo usermod -aG docker \$USER"
  else
    echo "-> Dang tai image: $VLLM_IMG (co the mat vai phut)..."
    docker pull "$VLLM_IMG" || echo "[WARN] Khong tai duoc $VLLM_IMG. Dat MI50_VLLM_IMAGE=<image> neu dung tag khac."
  fi
fi

if [ "$DO_HBM_V2" -eq 1 ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -f "$SCRIPT_DIR/13_setup_hbm_v2_engine.sh" ]; then
    bash "$SCRIPT_DIR/13_setup_hbm_v2_engine.sh"
  else
    echo "[WARN] Khong thay $SCRIPT_DIR/13_setup_hbm_v2_engine.sh"
  fi
fi

echo "=========================================================="
echo "  HOAN TAT CHUAN BI CHE DO TANG TOC MI50!"
echo "  - Mode 1 (ROCm gfx906) : $ENGINE_ROOT/llama.cpp-gfx906/build/bin/llama-server"
echo "  - Mode 2 (vLLM TP)     : Docker (${MI50_VLLM_IMAGE:-nalanzeyu/vllm-gfx906:latest})"
echo "  - Mode 3 (Vulkan RADV) : $ENGINE_ROOT/llama.cpp-vulkan/build/bin/llama-server"
echo "  - Mode 5 (HBM2-First)  : $ENGINE_ROOT/mi50-hbm-engine/engine/target/release/mi50-engine"
echo "=========================================================="
