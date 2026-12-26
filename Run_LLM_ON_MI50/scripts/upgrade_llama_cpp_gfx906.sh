#!/usr/bin/env bash
# ==============================================================================
# upgrade_llama_cpp_gfx906.sh - Build & nang cap an toan các Engine llama.cpp cho MI50 (gfx906)
# Ho tro song song 3 engine doc lap (bat/tat de dang tren Web Console):
#   bash scripts/upgrade_llama_cpp_gfx906.sh upstream   # Mode 1: ggml-org/llama.cpp (Mac dinh an toan)
#   bash scripts/upgrade_llama_cpp_gfx906.sh iacop      # Mode 2: iacopPBK/llama.cpp-gfx906 (DPP/Wave64 MMVQ)
#   bash scripts/upgrade_llama_cpp_gfx906.sh furnace    # Mode 3: sixvolts/llamacpp-gfx906-furnace (Qwen/MoE)
#   bash scripts/upgrade_llama_cpp_gfx906.sh all        # Build ca 3 ban song song
# Tinh nang:
#   - Sao luu llama-server.bak & tu dong khoi phuc neu build/smoke-test loi
#   - Chong bay build CPU-only (bat buoc GGML_HIP=ON + ldd libamdhip64)
# ==============================================================================
set -euo pipefail

TARGET="${1:-upstream}"

export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6
export HSA_ENABLE_SDMA=0

ENG_DIR="$HOME/mi50_rocm_engine"
mkdir -p "$ENG_DIR"

if ! command -v hipcc >/dev/null 2>&1; then
  echo "[LOI] Khong tim thay hipcc! Hay chay 01_setup_driver_rocm_mi50.sh truoc."
  exit 1
fi

build_one_engine() {
  local KEY="$1"
  local REPO_URL="$2"
  local FOLDER_NAME="$3"
  local LABEL="$4"

  local REPO_DIR="$ENG_DIR/$FOLDER_NAME"
  local BIN_DIR="$REPO_DIR/build/bin"
  local SRV_BIN="$BIN_DIR/llama-server"
  local BCH_BIN="$BIN_DIR/llama-bench"
  local BAK_DIR="$ENG_DIR/.bak_${KEY}"

  echo ""
  echo "=================================================================="
  echo "  [mode-mi50] BUILD ENGINE: $LABEL ($KEY)"
  echo "  Repo: $REPO_URL -> $REPO_DIR"
  echo "=================================================================="

  mkdir -p "$BAK_DIR"
  local HAD_BAK=0
  if [ -x "$SRV_BIN" ]; then
    cp -f "$SRV_BIN" "$BAK_DIR/llama-server.bak"
    [ -x "$BCH_BIN" ] && cp -f "$BCH_BIN" "$BAK_DIR/llama-bench.bak" || true
    HAD_BAK=1
    echo "[1/4] Da sao luu binary cu -> $BAK_DIR"
  fi

  local RC=0
  (
    set -euo pipefail
    echo "[2/4] Cap nhat ma nguon ($REPO_URL)..."
    if [ ! -d "$REPO_DIR/.git" ]; then
      git clone --depth 1 "$REPO_URL" "$REPO_DIR"
    fi
    cd "$REPO_DIR"
    OLD_REV="$(git rev-parse --short HEAD 2>/dev/null || echo 'none')"
    DEF_BR="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || echo 'master')"
    git fetch --depth 1 origin "$DEF_BR" 2>/dev/null || git fetch origin || true
    git reset --hard "origin/$DEF_BR" 2>/dev/null || git pull --ff-only || true
    NEW_REV="$(git rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
    echo "  Commit: $OLD_REV -> $NEW_REV (branch: $DEF_BR)"

    echo "[3/4] Bien dich ROCm HIP cho gfx906 (CPU threads: $(nproc))..."
    if [ -d "build" ] && ! grep -q "GGML_HIP:BOOL=ON" build/CMakeCache.txt 2>/dev/null; then
      echo "  [!] Phat hien build cu khong co GGML_HIP=ON -> xoa thu muc build de build lai sach!"
      rm -rf build
    fi

    HIPCXX="$(hipconfig -l)/clang" HIP_PATH="$(hipconfig -R)" \
    cmake -S . -B build \
      -DGGML_HIP=ON \
      -DAMDGPU_TARGETS=gfx906 \
      -DGGML_HIP_GRAPHS=ON \
      -DGGML_HIP_MMQ=ON \
      -DGGML_NATIVE=ON \
      -DLLAMA_BUILD_TESTS=OFF \
      -DLLAMA_BUILD_EXAMPLES=OFF \
      -DCMAKE_BUILD_TYPE=Release

    cmake --build build --config Release --target llama-server llama-bench -j "$(nproc)"

    echo "[4/4] Kiem thu binary moi..."
    VER_OUT="$("$SRV_BIN" --version 2>&1 || true)"
    echo "$VER_OUT"
    if ! echo "$VER_OUT" | grep -qiE "rocm|gfx906|ggml_cuda_init|hip"; then
      if command -v ldd >/dev/null 2>&1; then
        if ! ldd "$SRV_BIN" "$BIN_DIR"/libggml*.so* 2>/dev/null | grep -qiE "amdhip64|rocblas|hipblas|ggml-hip"; then
          echo "[LOI] Binary moi khong lien ket thu vien ROCm HIP (nguy co CPU-only)!"
          exit 1
        fi
      fi
    fi
    echo "[OK] Hoan tat $LABEL -> $SRV_BIN"
  ) || RC=$?

  if [ "$RC" -ne 0 ]; then
    echo "[LOI] Build $LABEL that bai (exit=$RC)!"
    if [ "$HAD_BAK" -eq 1 ] && [ -x "$BAK_DIR/llama-server.bak" ]; then
      mkdir -p "$BIN_DIR"
      cp -f "$BAK_DIR/llama-server.bak" "$SRV_BIN"
      [ -x "$BAK_DIR/llama-bench.bak" ] && cp -f "$BAK_DIR/llama-bench.bak" "$BCH_BIN" || true
      echo "[OK] Da tu dong khoi phuc binary cu an toan -> $SRV_BIN"
    fi
    return "$RC"
  fi
  return 0
}

case "$TARGET" in
  upstream|rocm_gfx906)
    build_one_engine "upstream" "https://github.com/ggml-org/llama.cpp.git" "llama.cpp" "Mode 1: Upstream llama.cpp (gfx906)"
    ;;
  iacop|gfx906_iacop)
    build_one_engine "iacop" "https://github.com/iacopPBK/llama.cpp-gfx906.git" "llama.cpp-iacop" "Mode 2: Fork iacopPBK (DPP/Wave64 MMVQ)"
    ;;
  furnace|gfx906_furnace)
    build_one_engine "furnace" "https://github.com/sixvolts/llamacpp-gfx906-furnace.git" "llamacpp-furnace" "Mode 3: Fork sixvolts Furnace (Qwen/MoE)"
    ;;
  all)
    build_one_engine "upstream" "https://github.com/ggml-org/llama.cpp.git" "llama.cpp" "Mode 1: Upstream llama.cpp (gfx906)"
    build_one_engine "iacop" "https://github.com/iacopPBK/llama.cpp-gfx906.git" "llama.cpp-iacop" "Mode 2: Fork iacopPBK (DPP/Wave64 MMVQ)" || echo "[CANH BAO] Fork iacop build loi, van giu Upstream an toan."
    build_one_engine "furnace" "https://github.com/sixvolts/llamacpp-gfx906-furnace.git" "llamacpp-furnace" "Mode 3: Fork sixvolts Furnace (Qwen/MoE)" || echo "[CANH BAO] Fork furnace build loi, van giu Upstream an toan."
    ;;
  *)
    echo "Cach dung: bash $0 [upstream|iacop|furnace|all]"
    exit 1
    ;;
esac
