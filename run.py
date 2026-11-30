# File: the single entry point. Runs the whole pipeline on a problem list:
#   1. read the problems (the organizers' JSONL file);
#   2. Lean environments: download the prebuilt ones from Hugging Face if ENVS has none yet (preparation/restore.py),
#      then compile whatever these problems still need (preparation/build.py);
#   3. check every problem's reference proof in its environment (one agent process per problem, no model);
#   4-6. run the agent on all problems at the same time (one process each, agent/runner.py): model loop, local
#      passes, version checks and selection happen inside each process;
#   7. collect the selected proofs into OUT/proofs.jsonl (the submission) and a summary with the run's timeline. This
#      is written in every case: a problem without a proof of its own (it failed) submits its reference proof.
# The final:   python run.py problems.jsonl --envs ENVS --out OUT --clock-start T0   (T0 = `date +%s` taken before the
#              model server setup: the 48 h include all setup, so they count from T0)
# Check only:  python run.py problems.jsonl --envs ENVS --out OUT --check-only (steps 1-3)
# Short test:  python run.py problems.jsonl --envs ENVS --out OUT --replies 6   (each problem stops after 6 replies)
# The model server (preparation/serve.sh) must be running, except with --check-only.

import argparse
import ctypes
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import settings
from agent.problem import load_case
from preparation.environments import read_environments, select_environment

ROOT = Path(__file__).resolve().parent
HF_ENVIRONMENTS = "grenadeComing/lean-refactor-envs"


# this is for: avoiding host memory-compaction stalls in Lean and its children; no host-wide settings change.
# Linux preserves this process setting across fork and exec. Other platforms have no prctl.
def disable_thp():
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    if prctl(41, 1, 0, 0, 0) != 0:   # PR_SET_THP_DISABLE
        error = ctypes.get_errno()
        print(f"Warning: cannot disable transparent huge pages: {os.strerror(error)}; continuing.",
              file=sys.stderr, flush=True)


# this is for: the code version of a run (commit and whether files differ from it), saved in run.json.
def git_state():
    # this is for: one git command's output.
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip()
    try:
        return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}
    except (OSError, subprocess.SubprocessError):
        return None


# this is for: step 2: make sure ENVS holds environments for these problems: restore from Hugging Face the first
# time, then compile what is missing. Both are separate scripts so they can also be run by hand.
def prepare_environments(problems_path, envs):
    if not (envs / "config.json").exists():
        subprocess.run([sys.executable, str(ROOT / "preparation/restore.py"), "--repo", HF_ENVIRONMENTS,
                        "--root", str(envs)], check=True)
    # The restored Lean toolchains: elan needs both PATH and its home, or it downloads every toolchain again into
    # ~/.elan. Mathlib caches for new projects go next to the environments instead of the home disk.
    os.environ["ELAN_HOME"] = str(envs / "elan")
    os.environ["PATH"] = f"{envs / 'elan' / 'bin'}:{os.environ['PATH']}"
    os.environ["MATHLIB_CACHE_DIR"] = str(envs / "mathlib_cache")
    subprocess.run([sys.executable, str(ROOT / "preparation/build.py"), "--input", str(problems_path),
                    "--config", str(envs / "config.json")])   # problems it cannot prepare fail in step 3


# this is for: steps 3-6 for one problem: pick its environment, load its Lean context, write the job file and run
# the agent process (agent/runner.py) to the end. Returns the problem's result dict.
def run_one(index, row, out, envs_config, base, config, limits, children, startup, stopping):
    folder = out / f"{index:02d}_{row['source']}"
    folder.mkdir()
    try:
        environment = select_environment(row, base, config)
        case = load_case(row, Path(environment["project_root"]))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {"name": row["name"], "index": index, "status": "environment_failed", "valid": False, "error": str(error)}
    job = {"problem": case, "environment": environment, "environments_config": str(envs_config),
           "out": str(folder / "run"), **limits}
    (folder / "job.json").write_text(json.dumps(job, ensure_ascii=False) + "\n")
    with (folder / "runner.log").open("w") as log:
        # Release the slot after the initial context/reference scoring, not after the entire problem.
        with startup:
            if stopping.is_set():
                return {"name": row["name"], "index": index, "status": "interrupted", "valid": False}
            process = subprocess.Popen([sys.executable, "-m", "agent.runner", str(folder / "job.json")], cwd=ROOT,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            children.append(process)
            if stopping.is_set():   # interruption may have happened between Popen and registration
                stop(process, signal.SIGINT)
            while process.poll() is None and not (folder / "run/startup_ready").exists():
                if stopping.wait(1):
                    break
        process.wait()
    result_path = folder / "run/result.json"
    if not result_path.exists():
        return {"name": row["name"], "index": index, "status": "runner_failed", "valid": False,
                "error": f"see {folder / 'runner.log'}"}
    return {**json.loads(result_path.read_text()), "index": index}


# this is for: stopping one agent process and everything in its process group.
def stop(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


# this is for: the summary of a finished run: how many problems are valid and the mean scores.
def summarize(results, count):
    valid = [r for r in results if r.get("valid")]
    summary = {"problems": count, "finished": len(results), "valid": len(valid),
               "statuses": {s: sum(r["status"] == s for r in results) for s in sorted({r["status"] for r in results})}}
    for key in ("length_reduction_pct", "heartbeat_reduction_pct", "zero_shot_pct", "combined_pct"):
        values = [r["metrics"][key] for r in valid if (r.get("metrics") or {}).get(key) is not None]
        summary[f"mean_{key}"] = sum(values) / len(values) if values else None
    return summary


# this is for: the run's timeline in summary.json, for the report (the 48 h include all setup): the clock start (taken
# before the model server setup), the start of run.py, environments ready, the first model request, the last problem's
# request stop and the written outputs, with the hours of each stretch.
def timeline(times, results):
    marks = [r.get("times") or {} for r in results]
    points = {**times,
              "first_model_request": min((m["first_request"] for m in marks if m.get("first_request")), default=None),
              "model_requests_stopped": max((m["requests_stopped"] for m in marks if m.get("requests_stopped")),
                                            default=None),
              "outputs_written": time.time()}
    stretches = [("model_server", "clock_start", "run_started"), ("environments", "run_started", "environments_ready"),
                 ("reference_checks", "environments_ready", "first_model_request"),
                 ("inference", "first_model_request", "model_requests_stopped"),
                 ("final_passes_and_selection", "model_requests_stopped", "outputs_written"),
                 ("total", "clock_start", "outputs_written")]
    hours = {name: round((points[b] - points[a]) / 3600, 2) if points.get(a) and points.get(b) else None
             for name, a, b in stretches}
    return {"times": {k: datetime.fromtimestamp(v).astimezone().isoformat(timespec="seconds") if v else None
                      for k, v in points.items()}, "hours": hours}


# this is for: step 7: the submission (one proof per problem) and the summary, written even when problems failed or
# the run was interrupted. A problem submits its runner's proof.lean (the selected proof) and otherwise its reference
# proof, never nothing; without a trailing newline, as the reference layout.
def write_outputs(out, rows, results, times):
    with (out / "proofs.jsonl").open("w") as proofs:
        for index, row in enumerate(rows, 1):
            proof = out / f"{index:02d}_{row['source']}" / "run/proof.lean"
            text = (proof.read_text() if proof.exists() else row["src"]).strip()
            proofs.write(json.dumps({"name": row["name"], "proof": text}, ensure_ascii=False) + "\n")
    finished = [results[index] for index in sorted(results)]
    (out / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in finished))
    summary = {**summarize(finished, len(rows)), "timeline": timeline(times, finished)}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


# this is for: the command line and steps 1-7 in order.
def main():
    parser = argparse.ArgumentParser(description="Lean Refactor Arena, open track: the whole pipeline.")
    parser.add_argument("problems", type=Path, help="problems in the Arena JSONL format")
    parser.add_argument("--envs", type=Path, required=True, help="directory of the Lean environments")
    parser.add_argument("--out", type=Path, required=True, help="new directory for this run's results")
    parser.add_argument("--replies", type=int, help="tests: stop each problem after this many model replies "
                                                    "instead of at the deadline")
    parser.add_argument("--clock-start", type=float, help="Unix time the 48 h started, taken before the model server "
                                                          "setup (default: now)")
    parser.add_argument("--check-only", action="store_true", help="only steps 1-3: environments and reference checks")
    args = parser.parse_args()
    disable_thp()   # before environment preparation or any Lean subprocess
    started = time.time() if args.clock_start is None else args.clock_start
    times = {"clock_start": started, "run_started": time.time()}   # the timeline in summary.json
    envs, out = args.envs.resolve(), args.out.resolve()
    out.mkdir(parents=True)

    # 1-2. Problems and environments.
    rows = [json.loads(line) for line in args.problems.read_text().splitlines() if line.strip()]
    prepare_environments(args.problems.resolve(), envs)
    base, config = read_environments(envs / "config.json")
    times["environments_ready"] = time.time()

    # 3-6. One agent process per problem; bound initial loading, then run all agents concurrently.
    if args.check_only:
        limits = {"check_only": True, "model": settings.MODEL}
    elif args.replies:
        limits = {"model": settings.MODEL, "max_replies": args.replies}
    else:
        limits = {"model": settings.MODEL, "run_started_unix": started,
                  "deadline_unix": started + 3600 * settings.FINAL_HOURS}
        print(f"Deadline: {datetime.fromtimestamp(limits['deadline_unix']).isoformat(timespec='minutes')}; "
              f"model requests stop {settings.FINALIZE_MARGIN_MINUTES} min earlier.", flush=True)
    (out / "run.json").write_text(json.dumps({"started_at": datetime.now(timezone.utc).isoformat(), "git": git_state(),
                                              "problems": str(args.problems.resolve()), "count": len(rows),
                                              **limits}, indent=2) + "\n")
    children, results = [], {}
    startup, stopping = threading.BoundedSemaphore(settings.STARTUP_CONCURRENCY), threading.Event()
    with ThreadPoolExecutor(max_workers=len(rows)) as pool:
        futures = {pool.submit(run_one, i, row, out, envs / "config.json", base, config, limits, children, startup, stopping): (i, row)
                   for i, row in enumerate(rows, 1)}
        try:
            for future in as_completed(futures):
                index, row = futures[future]
                try:
                    result = future.result()
                except Exception as error:   # one problem's failure must not cost the others their output
                    result = {"name": row["name"], "index": index, "status": "runner_failed", "valid": False,
                              "error": f"{type(error).__name__}: {error}"}
                results[index] = result
                print(f"[{index}/{len(rows)}] {result['name']}: {result['status']}", flush=True)
        except KeyboardInterrupt:
            stopping.set()   # queued problems must not start after interruption
            for process in children:   # stop every agent process (each runs in its own process group)
                stop(process, signal.SIGINT)
            raise
        finally:
            # 7. The submission file and a summary.
            summary = write_outputs(out, rows, results, times)
    print(json.dumps(summary, indent=2))
    return 0 if summary["valid"] == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
