#!/usr/bin/env bash
# ==============================================================================
# bench_mi50_p2p.sh - Do doi chung Pipeline (layer) vs Tensor (row) bang llama-bench
# Cach dung:
#   bash scripts/bench_mi50_p2p.sh /path/to/model.gguf [KV_TYPE]
# Luu y: Nen dung llama-server dang chay truoc khi benchmark de trong 32GB VRAM.
# ==============================================================================
set -euo pipefail

MODEL_PATH="${1:-}"
KV_TYPE="${2:-q8_0}"
OUT_LOG="${HOME}/mi50_p2p_bench.log"

if [ -z "$MODEL_PATH" ] || [ ! -f "$MODEL_PATH" ]; then
    echo "[LOI] Vui long truyen duong dan file .gguf can do!"
    echo "Vi du: bash $0 /home/ai/models/FB/Muse-Glimmer-30B-KQuant-17GB-Q4_K_M.gguf q8_0"
    exit 1
fi

BENCH_BIN=""
for cand in \
    "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench" \
    "$HOME/mi50_rocm_engine/llama.cpp-gfx906/build/bin/llama-bench" \
    "$(command -v llama-bench 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
        BENCH_BIN="$cand"
        break
    fi
done

if [ -z "$BENCH_BIN" ]; then
    echo "[LOI] Khong tim thay llama-bench!"
    exit 1
fi

export PATH="/opt/rocm/bin:$PATH"
export LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}"
export HSA_OVERRIDE_GFX_VERSION=9.0.6
export HSA_ENABLE_SDMA=0
export HIP_FORCE_DEV_KERNARG=1
export HIP_VISIBLE_DEVICES=0,1
export ROCR_VISIBLE_DEVICES=0,1
export NCCL_P2P_DISABLE=0
export GGML_CUDA_ENABLE_UNIFIED_MEMORY=0

{
    echo "=================================================================="
    echo "  [mode-mi50] BENCHMARK LAYER (PIPELINE) vs ROW (TENSOR) - $(date)"
    echo "  Model: $MODEL_PATH | KV: $KV_TYPE | GPUs: $HIP_VISIBLE_DEVICES"
    echo "=================================================================="
    echo ""
    echo ">>> Kich ban 1: --split-mode layer (Pipeline Parallelism - KHUYEN NGHI)"
    "$BENCH_BIN" -m "$MODEL_PATH" -ngl 99 -sm layer -ts 1,1 -fa 1 -ctk "$KV_TYPE" -ctv "$KV_TYPE" \
        -p 512,4096 -n 128 -d 0,4096,16384,32768 -r 2 || true

    echo ""
    echo ">>> Kich ban 2: --split-mode row (Tensor Parallelism - DOI CHUNG PCIe)"
    "$BENCH_BIN" -m "$MODEL_PATH" -ngl 99 -sm row -ts 1,1 -fa 1 -ctk "$KV_TYPE" -ctv "$KV_TYPE" \
        -p 512,4096 -n 128 -d 0,4096,16384,32768 -r 2 || true

    echo ""
    echo ">>> Ket qua da luu tai: $OUT_LOG"
} 2>&1 | tee "$OUT_LOG"
