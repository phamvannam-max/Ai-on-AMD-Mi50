#!/usr/bin/env bash
# ==============================================================================
# run_mi50.sh - Khoi chay chuan mode-mi50 (Pipeline Parallelism + P2P + HBM2)
# Cach dung:
#   bash scripts/run_mi50.sh /home/ai/models/model.gguf [CTX_SIZE] [KV_TYPE] [SPLIT_MODE] [PORT]
# Vi du:
#   bash scripts/run_mi50.sh /home/ai/models/FB/Muse-Glimmer-30B-KQuant-17GB-Q4_K_M.gguf 98304 f16 layer 1234
# ==============================================================================
set -euo pipefail

MODEL_PATH="${1:-}"
CTX_SIZE="${2:-32768}"
KV_TYPE="${3:-q8_0}"
SPLIT_MODE="${4:-layer}"
PORT="${5:-1234}"

if [ -z "$MODEL_PATH" ] || [ ! -f "$MODEL_PATH" ]; then
    echo "[LOI] Vui long truyen duong dan file .gguf hop le!"
    echo "Vi du: bash $0 /home/ai/models/model.gguf 32768 q8_0 layer 1234"
    exit 1
fi

LLAMA_BIN=""
for cand in \
    "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server" \
    "$HOME/mi50_rocm_engine/llama.cpp-gfx906/build/bin/llama-server" \
    "$(command -v llama-server 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
        LLAMA_BIN="$cand"
        break
    fi
done

if [ -z "$LLAMA_BIN" ]; then
    echo "[LOI] Khong tim thay binary llama-server!"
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

echo "[mode-mi50] Binary     : $LLAMA_BIN"
echo "[mode-mi50] Model      : $MODEL_PATH"
echo "[mode-mi50] Split Mode : $SPLIT_MODE (--tensor-split 1,1 | P2P=ON)"
echo "[mode-mi50] Context    : $CTX_SIZE | KV: $KV_TYPE | FlashAttn: ON | Port: $PORT"

exec "$LLAMA_BIN" \
    -m "$MODEL_PATH" \
    -ngl 99 \
    --split-mode "$SPLIT_MODE" \
    --tensor-split 1,1 \
    -fa on \
    -ctk "$KV_TYPE" -ctv "$KV_TYPE" \
    -c "$CTX_SIZE" \
    -b 2048 -ub 512 \
    --host 0.0.0.0 \
    --port "$PORT"
