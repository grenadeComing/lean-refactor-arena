# File: work the runner does itself on the proofs, in Lean only (no model calls): profile where the best proof spends
# its heartbeats, the heartbeat pass (cheaper equivalent tactics) and the length pass (shorter equivalent text) on
# the best proof, checking drafts the model wrote but never checked, scoring candidates, suggesting names for an
# unknown identifier, and checking the top candidates in every Lean version before selection.

import json
import math
import os
from pathlib import Path
import re
import time

import settings
from .candidates import proof_hash
from .lean.repl import ReplError
from .length_passes import LengthPasses, token_estimate
from .lean.scoring import without_comments
from .tool_output import prepare_result

SCORE_KEYS = ("length_reduction_pct", "heartbeat_reduction_pct", "zero_shot_pct", "combined_pct",
              "evaluation_complete", "tokens", "heartbeats", "error")
UNKNOWN_NAME = re.compile(r"[Uu]nknown (?:identifier|constant) ['`‘]([^'`’]+)")


# this is for: up to two non-overlapping large source spans from the existing profile, without more Lean calls.
# Counts use the same approximate tokenizer for each span and the full proof, never the scorer's exact count.
def length_regions(proof, spans, top_k=2):
    lines = proof.splitlines()
    total = token_estimate(without_comments(proof))
    regions = {}
    for span in spans:
        first, last = span["line"], span["end_line"]
        col, end_col = span["column"], span["end_column"]
        if not (1 <= first <= last <= len(lines) and 0 <= col <= len(lines[first - 1])
                and 0 <= end_col <= len(lines[last - 1]) and (first, col) < (last, end_col)):
            continue
        text = (lines[first - 1][col:end_col] if first == last else
                "\n".join([lines[first - 1][col:]] + lines[first:last - 1] + [lines[last - 1][:end_col]]))
        size = token_estimate(without_comments(text))
        # The entire proof or its entire body gives no localization; show its smaller spans instead.
        if not size or size >= total - 1:
            continue
        key = (first, col, last, end_col)
        regions[key] = {"line": first, "end_line": last, "source_tokens_estimate": size,
                        "proof_share_pct_estimate": round(100 * size / total, 1)}
    chosen = []
    for key, region in sorted(regions.items(), key=lambda item: (-item[1]["source_tokens_estimate"], item[0])):
        if any(key[:2] < other[2:] and other[:2] < key[2:] for other, _ in chosen):
            continue
        chosen.append((key, region))
        if len(chosen) == top_k:
            break
    return {"proof_source_tokens_estimate": total, "regions": [region for _, region in chosen],
            "meaning": "Approximate source size, excluding comments; not removable redundancy or predicted savings."}


# this is for: profiling the best proof with the trace profiler (agent/lean/trace_profile.py): its slowest tactics or
# blocks (lines, tactic, share of the heartbeats) and large source regions from that same compile.
# A failure never stops the run.
def main_hotspots(candidates, profiler, log, step, seconds=60, top_k=5):
    ranked, _ = candidates.ranking()
    main = next(iter(ranked), candidates.entries[0])
    measured = (main.get("metrics") or {}).get("heartbeats")
    # The profile is one compile (about 2-3x a plain check) that cannot stop halfway without restarting the REPL: it
    # is skipped when the last profile's time per heartbeat says this one would take longer than `seconds`.
    if measured and profiler.seconds_per_heartbeat and profiler.seconds_per_heartbeat * measured > seconds:
        log("runner_tool", tool_name="lean_profile", args={"candidate_id": main["candidate_id"]},
            result={"ok": False, "error": f"skipped: expected to take more than {seconds} s"}, elapsed_seconds=0)
        return None
    started = time.monotonic()
    try:
        proof = candidates.proof(main["candidate_id"])
        report = profiler.profile(proof, measured)
    except Exception as error:  # A profile is optional evidence; it must never end the run.
        log("runner_tool", tool_name="lean_profile", args={"candidate_id": main["candidate_id"]},
            result={"ok": False, "error": str(error)}, elapsed_seconds=time.monotonic() - started)
        return None
    # A block counts with its own heartbeats only (not those of the tactics inside it, listed on their own). Shares are
    # of the proof's measured heartbeats, which also include work outside the tactics (the header, the kernel check),
    # so the shares need not add up to 100.
    spans = sorted((s for s in report["spans"] if s["runs"] and s["own"]), key=lambda s: -s["own"])
    hotspots = [{"line": s["line"], "end_line": s["end_line"], "tactic": s["tactic"].strip()[:160],
                 "heartbeats": s["own"], "goals_run_on": s["runs"],
                 "share_pct": round(100 * s["own"] / report["total"], 1) if report["total"] else None}
                for s in spans[:top_k]]
    sizes = {"candidate_id": main["candidate_id"], **length_regions(proof, report["spans"])}
    log("runner_tool", tool_name="lean_profile", args={"candidate_id": main["candidate_id"]},
        result={"ok": True, "hotspots": hotspots, "length_regions": sizes,
                "outside_tactics": report["outside_tactics"]},
        elapsed_seconds=time.monotonic() - started)
    return {"candidate_id": main["candidate_id"], "hotspots": hotspots, "length_regions": sizes}


# this is for: running the heartbeat pass (agent/optimize.py) on the best proof for a few minutes; an improvement is
# saved and scored as a new candidate.
def heartbeat_pass(candidates, optimizer, scorer, compiler, log, step, seconds):
    best = candidates.best
    if not seconds or best is None:
        return None
    started = time.monotonic()
    compiler.repl.exchanges = None
    try:
        report = optimizer.run(candidates.proof(best["candidate_id"]), seconds)
    except (ReplError, OSError, ValueError, TimeoutError) as error:
        report = {"ok": False, "error": str(error)}
    result = {key: value for key, value in report.items() if key != "proof"}
    if report.get("ok") and report.get("changed"):
        checked = compiler.run(proof=report["proof"])
        if compiler.last_proof is not None:
            saved = candidates.record(compiler.last_proof, checked, step=step)
            result.update(saved, valid=bool(checked.get("valid")))
            if checked.get("valid"):
                result.update(score_checked(candidates, scorer, saved["candidate_id"]))
    log("runner_tool", tool_name="lean_optimize", args={"base": best["candidate_id"], "time_limit_seconds": seconds},
        result=result, elapsed_seconds=time.monotonic() - started)
    return result


# this is for: running the length pass (agent/length_passes.py) on the best proof (skipped if that proof was shortened
# before); an improvement is saved and scored as a new candidate.
def length_pass(candidates, scorer, compiler, log, step, seconds, when, done):
    best = candidates.best
    if not seconds or best is None:
        return None
    proof = candidates.proof(best["candidate_id"])
    if proof_hash(proof) in done:
        return None
    done.add(proof_hash(proof))
    reference = candidates.entries[0].get("metrics") or {}
    if not reference.get("tokens") or not reference.get("heartbeats"):
        return None
    passes = LengthPasses(compiler, {"tokens": reference["tokens"], "heartbeats": reference["heartbeats"]},
                          min_net_when_hb_worse=settings.LENGTH_PASS_MIN_NET_WHEN_HB_WORSE)
    started = time.monotonic()
    compiler.repl.exchanges = None
    try:
        report = passes.run(proof, seconds)
    except (ReplError, OSError, ValueError, TimeoutError) as error:
        report = {"ok": False, "error": str(error)}
    result = {key: value for key, value in report.items() if key != "proof"}
    if report.get("ok") and report.get("changed"):
        checked = compiler.run(proof=report["proof"])
        if compiler.last_proof is not None:
            saved = candidates.record(compiler.last_proof, checked, step=step)
            done.add(proof_hash(compiler.last_proof))
            result.update(saved, valid=bool(checked.get("valid")))
            if checked.get("valid"):
                result.update(score_checked(candidates, scorer, saved["candidate_id"]))
    log("runner_tool", tool_name="lean_shorten", args={"base": best["candidate_id"], "time_limit_seconds": seconds,
                                                       "when": when},
        result=result, elapsed_seconds=time.monotonic() - started)
    if result.get("valid"):
        print(f"[shorten] {when}: {best['candidate_id']} -> {result.get('candidate_id')} "
              f"length {report['before']['tokens']} -> {report['after']['tokens']} tokens, "
              f"heartbeats {report['before']['heartbeats']} -> {report['after']['heartbeats']}", flush=True)
        return {"base": best["candidate_id"], "candidate_id": result.get("candidate_id"), "score": result.get("score") or {}}
    return None


# this is for: compiling the newest drafts in workspace/ that were never checked (at most 2), so a good draft is not
# lost at a rebuild or at the end.
def check_unchecked_drafts(output_dir, compiler, candidates, log, step, limit=2, deadline=None):
    workspace = Path(output_dir) / "workspace"
    if not workspace.is_dir():
        return
    known = {entry["proof_hash"] for entry in candidates.entries}
    drafts = sorted(workspace.rglob("*.lean"), key=lambda path: path.stat().st_mtime, reverse=True)
    checked = 0
    for path in drafts:
        if checked >= limit or (deadline is not None and time.monotonic() >= deadline):
            break
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if not text or proof_hash(text) in known:
            continue
        checked += 1
        started = time.monotonic()
        relative = str(path.relative_to(Path(output_dir)))
        compiler.repl.exchanges = []
        result = compiler.run(proof_path=relative)
        proof = compiler.last_proof
        result = prepare_result(result, output_dir, f"runner_draft_step_{step:03d}_{checked:02d}",
                                title=f"Runner check of {relative}", exchanges=compiler.repl.exchanges)
        compiler.repl.exchanges = None
        if proof is not None:
            result.update(candidates.record(proof, result, step=step))
            known.add(proof_hash(proof))
        log("runner_tool", tool_name="lean_compile", args={"proof_path": relative}, result=result,
            elapsed_seconds=time.monotonic() - started)


# this is for: scoring every valid candidate that has no score yet.
def score_pending_candidates(candidates, scorer, log, deadline=None):
    for entry in candidates.entries:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if entry["valid"] and entry.get("metrics") is None:
            started = time.monotonic()
            args = {"candidate_id": entry["candidate_id"]}
            result = scorer.run(**args)
            log("runner_tool", tool_name="score_candidate", args=args, result=result,
                elapsed_seconds=time.monotonic() - started)


# this is for: scoring a valid proof right after its check; the score goes back with the check result.
def score_checked(candidates, scorer, candidate_id):
    score = scorer.run(candidate_id)
    brief = {key: round(score[key], 2) if isinstance(score[key], float) else score[key]
             for key in SCORE_KEYS if key in score}
    if "error" in score and "output_path" in score:
        brief["output_path"] = score["output_path"]
    return {"score": brief, "scored": candidates.get(candidate_id).get("metrics") is not None,
            **candidates.feedback()}


# this is for: for a failed check with an unknown identifier: up to 3 similar names that exist in the problem's
# context.
def similar_names(search, text, names=2, per_name=3):
    hints = {}
    for name in list(dict.fromkeys(UNKNOWN_NAME.findall(text)))[:names]:
        short = name.rsplit(".", 1)[-1]
        if len(short) < 3:
            continue
        found = search.run(short, scope="all", max_results=8)
        usable = [r["name"] for r in found.get("results") or [] if r.get("usable_here") and r["name"] != name]
        if usable:
            hints[name] = usable[:per_name]
    return hints


# this is for: whether a later call in the same reply already checks this draft (then the runner does not check it
# twice).
def checked_in_reply(later_calls, path):
    for call in later_calls:
        try:
            arguments = json.loads(call["function"]["arguments"])
        except (KeyError, TypeError, ValueError):
            continue
        if (isinstance(arguments, dict) and call["function"].get("name") in {"lean_compile", "lean_edit", "lean_try"}
                and any(str(arguments.get(key, "")).removeprefix("./") == path for key in ("proof_path", "path", "apply_to"))):
            return True
    return False


# this is for: how many candidates the selection compiles at once after the top one failed a version: at most
# settings.VERSION_CHECK_PARALLEL, fewer when free memory or idle cores are short, at least 1 (one at a time).
def version_batch_size():
    try:
        with open("/proc/meminfo") as meminfo:
            free_gb = next(int(line.split()[1]) for line in meminfo if line.startswith("MemAvailable:")) / 2**20
        idle_cores = (os.cpu_count() or 1) - os.getloadavg()[0]
    except (OSError, StopIteration, ValueError):
        return 1
    by_memory = (free_gb - settings.VERSION_CHECK_RESERVE_GB) // settings.VERSION_CHECK_GB_PER_COMPILE
    by_cores = idle_cores // settings.VERSION_CHECK_PARALLEL
    return int(max(1, min(settings.VERSION_CHECK_PARALLEL, by_memory, by_cores)))


# this is for: checking candidates by their best possible Combined score; stop once none can beat
# a fully measured proof, or at the deadline. No fixed number of candidates: when the top ones all fail an older
# version (often variants of one proof), a proof that passes every version can be far down the ranking. Missing
# measurements never justify pruning a candidate. After the top candidate fails a version, the next ones are
# compiled in batches (version_batch_size); the order, the stop rule and the selection stay the same.
def verify_top_versions(candidates, scorer, log, max_checked=None, deadline=None):
    if not hasattr(scorer, "verify_versions"):
        return

    # this is for: an exact score when known, otherwise an optimistic all-versions-pass bound.
    def upper_bound(entry):
        metrics = entry.get("metrics") or {}
        combined = metrics.get("combined_pct")
        if combined is not None and math.isfinite(combined):
            return combined
        length, heartbeat = metrics.get("length_reduction_pct"), metrics.get("heartbeat_reduction_pct")
        if length is None or heartbeat is None or not all(map(math.isfinite, (length, heartbeat))):
            return math.inf
        return (length + heartbeat + 100) / 3

    order = sorted((e for e in candidates.entries if e["valid"]),
                   key=upper_bound, reverse=True)
    started, results, reason = time.monotonic(), {}, "exhausted"
    complete = [e["metrics"]["combined_pct"] for e in candidates.entries
                if e["valid"] and (e.get("metrics") or {}).get("combined_pct") is not None]
    best = max(complete, default=-math.inf)
    checked, parallel, prefetched, batches = 0, False, set(), []
    for position, entry in enumerate(order):
        candidate_id = entry["candidate_id"]
        # A candidate whose batch is already compiled is still recorded after the deadline (no new compile needed).
        if deadline is not None and time.monotonic() >= deadline and candidate_id not in prefetched:
            reason = "deadline"
            break
        if upper_bound(entry) <= best:
            reason = "score_bound"
            break
        if candidate_id != "candidate0":
            if max_checked is not None and checked >= max_checked:
                reason = "candidate_limit"
                break
            checked += 1
        if parallel and candidate_id not in prefetched:
            # Once the top candidate fails a version, the next candidates that could still win are compiled together;
            # the loop below still records and compares them one by one in this order.
            batch = [e["candidate_id"] for e in order[position:position + version_batch_size()] if upper_bound(e) > best]
            scorer.prefetch_versions(batch)
            prefetched.update(batch)
            batches.append(len(batch))
        results.update(scorer.verify_versions([candidate_id]))
        combined = results[candidate_id].get("combined_pct")
        if combined is not None and math.isfinite(combined):
            best = max(best, combined)
        if not parallel and hasattr(scorer, "prefetch_versions") and results[candidate_id].get("zero_shot_pct") != 100:
            parallel = True
    known = {e["candidate_id"]: e.get("metrics") or {} for e in candidates.entries if e["valid"]}
    known.update(results)
    found = any(result.get("zero_shot_pct") == 100 for result in known.values())
    found_nonreference = any(cid != "candidate0" and r.get("zero_shot_pct") == 100
                             for cid, r in known.items())
    keys = ("zero_shot_pct", "combined_pct", "versions_passed", "versions_checked", "versions_total", "error")
    log("runner_tool", tool_name="verify_versions",
        args={"candidates": list(results), "found_all_versions": found,
              "found_nonreference_all_versions": found_nonreference, "stop_reason": reason, "batch_sizes": batches},
        result={cid: {k: r.get(k) for k in keys if k in r} for cid, r in results.items()},
        elapsed_seconds=time.monotonic() - started)
    print("[versions] " + ", ".join(f"{cid} {r.get('versions_passed')}/{r.get('versions_total')}" for cid, r in results.items())
          + f" (stopped: {reason})"
          + ("" if found or reason == "deadline" else " (no checked proof confirmed to pass every version)"), flush=True)


# this is for: one sentence about the best candidate, for the runner's continue message.
def best_summary(candidates):
    best = candidates.best
    metrics = (best or {}).get("metrics") or {}
    if best is None or metrics.get("length_reduction_pct") is None or metrics.get("heartbeat_reduction_pct") is None:
        return ""
    return (f" Best so far: {best['candidate_id']} (length -{metrics['length_reduction_pct']:.1f}%, "
            f"heartbeats -{metrics['heartbeat_reduction_pct']:.1f}%).")
