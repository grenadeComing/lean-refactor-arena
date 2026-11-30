#!/bin/bash
# File: starts our model server on the 4x A100 node: installs vLLM if needed, downloads Qwen3.8-Flash-Next-FP8
# (~173 GiB) to $DATA/qwen38, patches vLLM for A100 (preparation/patch_vllm_a100.py), serves the model on :8000 and
# checks one tool call with thinking (preparation/smoke.py). vLLM keeps running in the background for run.py.
# Usage: DATA=/data bash preparation/serve.sh 2>&1 | tee serve_setup.log   (needs ~400 GB free at $DATA)
# Serving flags: 4 GPUs (tensor + expert parallel), 64 sessions, prefix caching, and 96 GB of CPU memory for KV cache
# offloading (with 60 sessions at up to 60k tokens the GPU KV cache alone evicts the shared prefixes; measured
# 2026-10-24: ~950 output tok/s without offloading, ~1250-1500 with it). To be confirmed in the GPU rehearsal.
set -u
DATA=${DATA:-/data}
MODEL=Qwen/Qwen3.8-Flash-Next-FP8
cd "$(dirname "$0")"
t0=$(date +%s); stamp() { echo "[$(date "+%F %T")] [$(( ($(date +%s) - t0) / 60 )) min] $*"; }

stamp "GPUs"; nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
stamp "GPU interconnect (NV# = NVLink; PIX/PXB/PHB/NODE/SYS = PCIe paths)"; nvidia-smi topo -m
stamp "CPU and memory"; nproc; free -g | head -2; df -h "${DATA:-/workspace}" | tail -1
if [ -f "$DATA/venv/bin/activate" ]; then
  stamp "using the prepared venv at $DATA/venv"; source "$DATA/venv/bin/activate"
else
  stamp "installing vLLM and the downloader"
  # vLLM pinned: patch_vllm_a100.py and the serving flags were tested with 0.31.0 (torch 2.13.0+cu130).
  pip install -q vllm==0.31.0 openai huggingface_hub 2>&1 | tail -2
fi
python -c "import vllm, torch; print('vllm', vllm.__version__, '| torch', torch.__version__, '| cuda', torch.version.cuda)"
# Triton compiles a C helper against Python.h and FlashInfer JIT-compiles its sampling kernels for A100 with nvcc and
# g++ when vLLM starts; the Deep Learning image has neither the Python headers nor g++.
if [ ! -f "$(python -c 'import sysconfig; print(sysconfig.get_paths()["include"])')/Python.h" ] || ! command -v g++ > /dev/null; then
  stamp "installing the Python headers and g++"
  { sudo apt-get -o DPkg::Lock::Timeout=600 update -q && sudo apt-get -o DPkg::Lock::Timeout=600 install -y -q python3-dev g++; } \
    > apt.log 2>&1 || { tail -5 apt.log; exit 1; }
fi

if [ -f "$DATA/qwen38/config.json" ] && [ -f "$DATA/download.log" ]; then
  stamp "using the prepared weights at $DATA/qwen38"
else
  stamp "downloading $MODEL (~173 GiB)"
  HF_XET_HIGH_PERFORMANCE=1 hf download "$MODEL" --local-dir "$DATA/qwen38" > "$DATA/download.log" 2>&1 \
    || { tail -5 "$DATA/download.log"; rm -f "$DATA/download.log"; exit 1; }
fi
du -sh "$DATA/qwen38"

python patch_vllm_a100.py || exit 1
stamp "starting vLLM (tensor parallel 4, expert parallel)"
# Expert parallel: on A100 (no native FP8) the FP8 MoE layers need whole experts per GPU; tensor parallel alone splits
# each expert's 640 columns into 160, which no FP8 MoE backend accepts with 128-wide weight blocks.
vllm serve "$DATA/qwen38" --served-model-name qwen --tensor-parallel-size 4 --enable-expert-parallel --max-model-len 131072 \
  --gpu-memory-utilization 0.95 --kv-offloading-size 96 --kv-offloading-backend native \
  --enable-prefix-caching --max-num-seqs 64 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder --reasoning-parser qwen3 \
  > serve.log 2>&1 &
for i in $(seq 1 180); do
  curl -s localhost:8000/v1/models > /dev/null && break
  if ! pgrep -f "vllm serve" > /dev/null; then stamp "vLLM exited:"; tail -40 serve.log; exit 1; fi
  sleep 15
done
curl -s localhost:8000/v1/models > /dev/null || { stamp "vLLM did not come up in 45 min:"; tail -40 serve.log; exit 1; }
stamp "vLLM is up"; grep -iE "KV cache|maximum concurrency|GPU blocks" serve.log | tail -3

stamp "smoke test: one tool call with thinking"
python smoke.py || { stamp "no tool call in 3 tries; stopping"; exit 1; }

stamp "done; vLLM keeps serving on :8000 for run.py"
