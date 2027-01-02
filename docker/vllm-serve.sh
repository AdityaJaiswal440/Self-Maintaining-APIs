#!/usr/bin/env bash
# Launch Tier 1 local open-weights serving on 2x24 GB GPUs (RTX 4500 Ada / SM 8.9)
# Usage: LOCAL_MODEL_ID=Qwen/Qwen3.6-35B-A3B-FP8 ./docker/vllm-serve.sh
set -euo pipefail

LOCAL_MODEL_ID="${LOCAL_MODEL_ID:-Qwen/Qwen3.6-35B-A3B-FP8}"
HOST="${LLM_HOST:-127.0.0.1}"
PORT="${LLM_PORT:-8000}"

# WSL2 multi-GPU (TP=2 over PCIe, no NVLink) safeguards (ARCHITECTURE.md Section 6.6)
export NCCL_IB_DISABLE=1
export NCCL_P2P_DISABLE=1
export VLLM_WSL2_ENABLE_PIN_MEMORY=1

exec vllm serve "$LOCAL_MODEL_ID" \
  --served-model-name patchwright-local \
  --tensor-parallel-size 2 \
  --dtype auto \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.88 \
  --max-num-seqs 8 \
  --enable-prefix-caching \
  --host "$HOST" \
  --port "$PORT"
