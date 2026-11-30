# Lean Refactor Arena — open track

Open-track entry (`grenadeComing`, **79.25 Combined**) in the [Lean Refactor Arena](https://huggingface.co/spaces/delta-lab-ai/lean-refactor-arena) at the [NeurIPS 2026 Workshop on AI for Verifiable Coding](https://vericodegen.github.io/). An agent that makes Lean 4 proofs shorter and faster using a single frozen open-weight model served by vLLM on 4x A100 GPUs.

## What the system is

- **One general agent**: one open-weight model (not fine-tuned) with a tool harness; the same code, prompts and
  settings for every problem.
- **Generic prompts**: the prompts explain the metric, the tools and the workflow, with short generic advice; no
  proof techniques or content written for a particular benchmark problem (`agent/prompts/`).
- **Engineering for the fixed hardware**: the work goes into throughput and search on 4x A100 and the CPUs: 60
  problems at once, CPU KV-cache offloading, context rebuilds, Lean-only passes, parallel version checks.
- **Only fully checked proofs**: no `set_option`, `native_decide`, `sorry`, metaprogramming or new declarations;
  every accepted proof is kernel-checked (see "Proof validity" below).

## Workflow

1. **Download** the model and the Lean environments (both public, no token):
   - Model `Qwen/Qwen3.8-Flash-Next-FP8` (open weights, FP8, ~173 GB, not fine-tuned):
     https://huggingface.co/Qwen/Qwen3.8-Flash-Next-FP8
   - Lean environments `grenadeComing/lean-refactor-envs` (our pack of the Lean projects, toolchains and REPLs that
     the warm-up and final problems list; updated on 2026-11-01, after the final problems were released):
     https://huggingface.co/datasets/grenadeComing/lean-refactor-envs
2. **Set up**, both at the same time: vLLM serves the model on the GPUs (`preparation/serve.sh`), while `run.py`
   builds whatever the pack lacks on the CPUs and checks every problem's reference proof.
3. **Agent run**: all problems at once, one process each (`agent/runner.py`). The model reads, edits and compiles
   proofs with 9 tools; every valid proof becomes a scored candidate. Discovery in the first 60% of the time, then
   refinement (`REFINEMENT_START`). When a conversation reaches 60k input tokens (`REBUILD_CONTEXT_TOKENS`), it is
   rebuilt: a fresh prompt plus one checkpoint message with the best proofs, failed attempts and the model's own
   notes (what the checkpoint holds is described at the top of `agent/context.py`).
4. **End phase** (the last 50 minutes, no model): the runner shortens and speeds up the best proof with Lean only (up
   to 9 min), then compiles candidates in every Lean version the problem lists, best possible score first, until no
   remaining candidate can do better (up to 6 at a time once the top one fails a version), and selects the best
   Combined score.
5. **Output** in the `--out` folder: `proofs.jsonl`, one proof per problem (the submission, in the reference layout),
   plus `results.jsonl` (scores per problem) and `summary.json` (means and the timeline).

## How to run

The 48 h include all setup: take the clock start before the first command and pass it to `run.py`. Model requests
stop 50 min before clock start + 48 h, and the outputs are written by then.

```sh
date +%s > /data/t0                                   # the clock start, before any setup
pip install -r requirements.txt vllm==0.31.0
DATA=/data bash preparation/serve.sh > serve_setup.log 2>&1 &   # step 2, GPUs: the model server on :8000
python run.py problems.jsonl --envs /data/envs --out runs/final --clock-start $(cat /data/t0)   # steps 2-5
```

These commands run for about 48 h: start them inside `tmux`/`screen` or as a batch job, so that closing the
terminal does not stop them.

Short test: `python run.py problems.jsonl --envs ENVS --out OUT --replies 6` (6 model replies per problem).
`--check-only` stops after the reference checks.

Submitted code: this archive, tag `final-20261103.10` of this repository.

## Requirements

- **GPUs**: 4x NVIDIA A100 80GB, a driver supporting CUDA 13 (`serve.sh` installs vLLM 0.31.0 and patches it for A100).
- **CPU**: ~48 cores or more (each problem has its own process and Lean REPL; Lean checks are CPU work).
- **RAM**: 384 GB or more. vLLM alone holds ~170 GB of host memory: the CPU KV-cache offloading
  (`--kv-offloading-size 96` in `serve.sh`, 96 GiB, for throughput) and the model's FP8 n-gram embedding table
  (~50 GB), which vLLM keeps in pinned host memory. Each Lean REPL takes 1-4 GB more.
- **Disk**: ~350 GB on a **local** disk (model ~173 GB, Lean environments ~110 GB). Not on NFS: Lean times out there.
- **Software**: Linux x86_64, Python 3.10+ (`python` on PATH), git, curl; `sudo apt-get` for `python3-dev` and `g++`
  if missing. Nothing Lean-related needs to be installed beforehand.
- **Network**: Hugging Face, GitHub (Lean checkouts missing from the pack) and the Mathlib cache. One tool also asks
  LeanSearch (https://leansearch.net) for lemma names; it is optional and turned off when the service does not answer.

Tested end to end with 60 problems at once on a GCP `a2-ultragpu-4g` (680 GB RAM), a rented 4x A100 container
(~930 GB) and a 4x A100 node with 1 TB RAM (the final run).

## Details

- **Concurrency**: each problem has at most one model request in flight, and vLLM runs up to 64 at once
  (`--max-num-seqs 64`), so 60 problems do not wait for a free slot; our 60-problem runs had no preempted requests.
  At most 8 problems load their Lean context at a time. `run.py` turns off transparent huge pages for its own processes (they
  stalled Lean on a fragmented host); no host setting is changed.
- **Lean time limits**: 30 min for the reference check (one reference takes over 6 min); later commands get
  max(300 s, 3x the reference check time).
- **Proof validity**: a proof containing `set_option`, `native_decide`, `sorry`, `axiom`, metaprogramming or new
  declarations is rejected, and the axioms of every accepted proof are checked, so every proof is fully kernel-checked
  (the list: `FORBIDDEN` in `agent/tools/lean_compile_tool.py`; the axiom check is in the same file).
- **Logs**: each problem's folder in `--out` keeps its conversation log and every candidate; `serve_setup.log` has
  the time of each model server step.

## Where things are

| Path | What it is for |
|---|---|
| `run.py` | the single entry point, steps 2-5 |
| `settings.py` | the fixed numbers (model, time split, context size, pass durations, version checks) |
| `preparation/` | the model server (`serve.sh`) and the Lean environments (download, build) |
| `agent/runner.py` | one problem's loop |
| `agent/model.py` | model requests and retries |
| `agent/context.py` | the checkpoint a long conversation restarts from |
| `agent/passes.py`, `agent/optimize.py`, `agent/length_passes.py` | the runner's own Lean-only work on proofs |
| `agent/candidates.py`, `agent/lean/scoring.py`, `agent/lean/versions.py` | candidates, scores, version checks, selection |
| `agent/tools/` | the 9 tools the model uses |
| `agent/prompts/` | the system prompt (generic advice only) |
| `problems/` | test problems in the organizers' format (the 15 warm-up problems, 18 held-out theorems) |
| `tests/` | unit tests; `api_run.py` runs the same code against a hosted API (not part of the pipeline) |
| `CODE_MAP.md` | every function with its length and purpose |
