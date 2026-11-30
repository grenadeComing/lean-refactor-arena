# Lean Refactor Arena — open track

An agent that makes Lean 4 proofs shorter and faster, with an open-weight model (Qwen3.8-Flash) served by vLLM on
4x A100. This branch holds only the final design; experiments live on other branches.

## The pipeline (one command: `run.py`)

1. **Problems.** The organizers' JSONL file (statement, reference proof, Lean versions per problem).
2. **Lean environments.** Download the prebuilt ones from Hugging Face (`preparation/restore.py`), then compile what
   these problems still need (`preparation/build.py`: missing checkouts, Mathlib cache, the problems' files, REPLs).
   A Lean patch release without a tag in the REPL repository (the final lists v4.33.1 and v4.34.1) gets the REPL
   source of its minor release (v4.33.0, v4.34.0) built with its own toolchain.
3. **Check.** Every problem's reference proof is compiled and scored in its own environment.
4. **Agent.** All problems run at the same time, one process each (`agent/runner.py`): the model searches, edits
   and checks proofs with tools; every valid proof becomes a scored candidate. Discovery for the first 60% of the
   time, then refinement; long conversations are rebuilt from a checkpoint at 80k tokens.
   Rebuilds aim for a conservative 52k byte-based input bound; exceeding that target does not stop the problem.
   Compact length locations and a failed-draft pointer are dropped only after larger optional evidence, before notes.
   The separate 131072 input bound still guards every request.
5. **Local optimization.** The runner shortens and speeds up the best proof itself (Lean only, no model).
6. **Selection.** The top candidates are compiled in every Lean version the problem lists, and the one with the
   best Combined score (zero-shot included) is selected. Model requests stop 30 min before the 48 h deadline;
   steps 5-6 run in those 30 min.
7. **Submission.** `OUT/proofs.jsonl`, one proof for every problem: its selected proof, or its reference proof if
   the problem failed.

## Requirements

Tested on a GCP `a2-ultragpu-4g` (4x A100 80GB, 48 vCPUs, 680 GB RAM) and on a rented 4x A100 80GB container
(2x AMD EPYC 7742, 54-CPU quota, ~930 GB RAM limit), each with 60 problems at once.

- **GPUs**: 4x NVIDIA A100 80GB (tensor parallel 4 + expert parallel). Driver supporting CUDA 13 (`serve.sh` installs
  vLLM 0.31.0 with torch 2.13.0+cu130 and patches it for A100, `preparation/patch_vllm_a100.py`).
- **CPU**: ~48 cores or more. Each problem has its own agent process and Lean REPL; Lean checks, the runner's
  optimization passes and the final version checks are CPU work.
- **RAM**: 256 GB or more: vLLM keeps a 96 GiB CPU KV cache (`--kv-offloading-size 96`) plus one Lean REPL per
  problem (1-4 GB each) and the file cache of the Lean environments.
- **Disk**: ~350 GB free on a **local** disk: model ~173 GB (`$DATA/qwen38`), Lean environments ~110 GB (`--envs`),
  plus builds and outputs. Do not put the environments on a network file system (NFS made Lean REPLs time out).
- **Software**: Linux x86_64, Python 3.10+ with pip, the command `python` on PATH (`serve.sh` calls `python`), git,
  curl; `sudo apt-get` for `python3-dev` and `g++` if missing (`serve.sh` installs them). Lean toolchains (elan) come
  with the environment pack; nothing Lean-related needs to be installed beforehand.
- **Network**: Hugging Face (the model `Qwen/Qwen3.8-Flash-Next-FP8` and the public environment pack
  `grenadeComing/lean-refactor-envs`; no token needed), GitHub (Lean checkouts missing from the pack) and the Mathlib
  cache. LeanSearch is optional: the `lean_search` tool is turned off when its server does not answer.

**Concurrency.** All problems run at the same time, one agent process each (60 problems tested). vLLM serves up to 64
requests at once (`--max-num-seqs 64`), so 60 problems do not queue for the model. At most 8 problems load their
Lean context and score their reference proof at the same time (`STARTUP_CONCURRENCY`); the others start as slots free
up (60 problems were all running within ~4 minutes). `run.py` turns off transparent huge pages for itself and every
child (`prctl`, no host setting changed): on a host with fragmented memory, Lean's huge-page requests otherwise stall
in kernel memory compaction (one `lake env` took 9 minutes). A reference check that times out is retried twice.

**Lean time limit.** The reference proof is checked with a 30-minute limit (`REFERENCE_TIMEOUT_SECONDS`; one final
reference proof takes over 6 minutes to compile). Each later Lean command of that problem gets
max(300 s, 3 x the reference check time) (`LEAN_TIMEOUT_SECONDS`, `LEAN_TIMEOUT_PER_REFERENCE`), so fast problems keep
300 s and slow ones can still run.

**Measured at 60 problems (4x A100, 80k rebuild).** ~950-1,800 output tokens/s depending on the total context in
flight (lowest when most conversations are near 80k), no preemption, ~22-26 model calls per problem per hour.
The end of the run (passes, version checks, selection for 60 problems) took ~10-15 minutes of the 30-minute margin.

## Running it

Use the submitted code archive (or tag `final-20261101.1` of this repository).

The 48 h include all setup (organizers, 2026-10-28): take the clock start before the first setup command and pass
it to `run.py`, which stops model requests 30 min before clock start + 48 h and writes the outputs by then.

```sh
date +%s > /data/t0                                   # the clock start, before any setup
pip install -r requirements.txt
DATA=/data bash preparation/serve.sh                  # the model server on :8000 (keeps running)
python run.py problems.jsonl --envs /data/envs --out runs/final --clock-start $(cat /data/t0)   # the final
python run.py problems.jsonl --envs ENVS --out OUT --check-only          # steps 1-3 only
python run.py problems.jsonl --envs ENVS --out OUT --replies 6           # short test: 6 model replies per problem
```

`OUT/summary.json` records the timeline (`timeline`): the clock start, the start of `run.py`, environments ready,
the first model request, the last request stop and the written outputs, with the hours of each stretch (model server,
environments, reference checks, inference, final passes and selection, total). `serve_setup.log` has the wall-clock
time of each model server step.

The final pipeline uses only the local vLLM server. `tests/api_run.py` (not part of the pipeline) runs the same code
against Qwen Cloud's hosted API, to test it on machines without GPUs.

Test problems in the organizers' format: `problems/warmup.jsonl` (the 15 warm-up problems) and
`problems/heldout.jsonl` (18 further theorems from the same four libraries, picked by a fixed rule written before any
run: per library the longest non-warm-up tactic proofs, used to check that changes generalize beyond the warm-up).

## Where things are

| Path | What it is for |
|---|---|
| `run.py` | the single entry point, steps 1-7 |
| `settings.py` | the fixed numbers (model, time split, context size, pass durations) |
| `preparation/` | environments (restore, build, pack, environment selection) and the model server (serve.sh) |
| `agent/runner.py` | one problem's loop |
| `agent/model.py` | model requests and retries |
| `agent/context.py` | the checkpoint a long conversation is rebuilt from |
| `agent/passes.py`, `agent/optimize.py`, `agent/length_passes.py` | the runner's own Lean-only work on proofs |
| `agent/candidates.py`, `agent/lean/scoring.py`, `agent/lean/versions.py` | candidates, scores, version checks, selection |
| `agent/tools/` | the 9 tools the model uses |
| `agent/prompts/` | the system prompt (generic advice only) |
| `tests/` | tests; `check_comments.py`, `code_map.py`, `api_run.py` (API test runs, not part of the pipeline) |
| `CODE_MAP.md` | every function with its length and purpose |

Every file starts with a `# File:` comment and every function has a `# this is for:` comment
(`python tests/check_comments.py` checks this).
