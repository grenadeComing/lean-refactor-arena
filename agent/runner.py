# File: the agent for one problem. run.py starts one of these per problem as a separate process:
#     python -m agent.runner JOB.json
# JOB.json (written by run.py) holds the problem, its Lean environment, the model server and the limit (a deadline
# for the final, or a reply cap for tests). The loop:
#   1. check and score the reference proof (the problem is skipped if its environment does not load);
#   2. discovery: the model calls tools (search, compile, edit, inspect, try, files); every valid proof becomes a
#      scored candidate; the runner adds its own Lean-only help (draft checks, name hints, hotspots of a new best);
#   3. when the conversation reaches 80k tokens, the model first updates its notes, then the conversation is rebuilt
#      from a checkpoint (after a heartbeat pass and a length pass on the best proof);
#   4. after 60% of the time (or of the reply cap) the same rebuild switches to refinement;
#   5. at the end: heartbeat and length passes on the best proof, version checks of the top candidates, selection.
# Output in the job's directory: result.json, proof.lean (the selected declaration), log.jsonl, conversation.log,
# candidates/, tool_outputs/, handoff/ (checkpoints) and workspace/ (the model's drafts and notes).

import hashlib
import json
from pathlib import Path
import sys
import time

import settings
from .candidates import Candidates
from .context import checkpoint, input_token_bound, read_events, rebuilt_messages
from .lean.repl import PersistentLeanRepl
from .lean.scoring import CandidateScorer
from .lean.trace_profile import TraceProfiler
from .model import make_client, request, wait_for_server
from .optimize import ProofOptimizer
from .passes import (best_summary, check_unchecked_drafts, checked_in_reply, heartbeat_pass, length_pass,
                     main_hotspots, score_checked, score_pending_candidates, similar_names, verify_top_versions)
from .problem import final_declaration
from .prompts import system_prompt
from .run_log import RunLog
from .tool_output import model_view, prepare_result
from .tools import (LeanCompileTool, LeanEditTool, LeanInspectNameTool, LeanInspectTool, LeanSearchTool,
                    LeanTryTool, ReadFileTool, SearchProjectTool, WriteFileTool)
from .tools.lean_search_tool import check_lean_search_health

NOTES_REMINDER = (
    "This conversation is close to its context limit. The runner will soon rebuild it from the saved "
    "candidates, failure summaries and workspace/notes.md, so earlier turns will no longer be visible. "
    "Update workspace/notes.md now with what the checkpoint cannot show: routes tried and why they failed, "
    "candidate IDs and checked outcomes, hypotheses still untested, and the next concrete check. "
    "Do not turn a failed attempt into an unsupported claim that its whole route is impossible. Then continue.")
CHECK_TOOLS = {"lean_compile", "lean_edit", "lean_try"}
REPL_TOOLS = {"lean_compile", "lean_edit", "lean_inspect", "lean_try", "lean_inspect_name"}


# this is for: the moment model requests must stop: the deadline minus the margin for the end-of-run passes.
# None in reply-cap mode (tests).
def stop_time(job):
    if job.get("deadline_unix") is None:
        return None
    return job["deadline_unix"] - 60 * settings.FINALIZE_MARGIN_MINUTES


# this is for: deciding when this problem switches from discovery to refinement: after 60% of its request time
# (moved by up to +-1% per problem, from a hash of its name, so problems do not all rebuild at once), or in
# reply-cap mode after 60% of the replies.
def time_to_refine(job, name, step):
    stop = stop_time(job)
    if stop is None:
        return step >= int(settings.REFINEMENT_START * job["max_replies"])
    shift = settings.REFINEMENT_STAGGER * (int(hashlib.sha256(name.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF - 0.5)
    started = job["run_started_unix"]
    return time.time() >= started + (settings.REFINEMENT_START + shift) * (stop - started)


# this is for: the reason requests stop before request `step`, or None to continue: past the deadline, or (tests)
# past the reply cap.
def limit_reached(job, step):
    stop = stop_time(job)
    if stop is not None and time.time() >= stop:
        return "deadline"
    if job.get("max_replies") is not None and step > job["max_replies"]:
        return "reply_cap"
    return None


# this is for: running one problem from the reference check to the selected proof (steps 1-5 in the file header).
# Returns (result dict, final declaration text or None). With client None (check-only mode) it stops after
# checking and scoring the reference and checking its other Lean versions.
def run_problem(case, job, compiler, client, log, out, lean_search=True, scorer=None):
    out = Path(out)
    compiler.directory = out.resolve()

    # 1. The reference proof: does the environment load, does the proof compile, what are its length and heartbeats.
    # It gets a long limit (some references compile for minutes); its time then sets this problem's REPL limit.
    compiler.repl.timeout = settings.REFERENCE_TIMEOUT_SECONDS
    for attempt in range(1, settings.BASELINE_ATTEMPTS + 1):
        compiler.repl.exchanges = []
        started = time.monotonic()
        try:
            baseline = prepare_result(compiler.run(case["reference_proof"]), out, "baseline",
                                      title="Reference proof check", exchanges=compiler.repl.exchanges)
        finally:
            compiler.repl.exchanges = None
        seconds = time.monotonic() - started
        log("baseline", case=case, result=baseline, attempt=attempt, seconds=round(seconds, 1))
        # The REPL closes itself on timeout, so the next attempt starts a fresh process/context.
        if baseline.get("valid") or baseline.get("error") not in (
                "Lean REPL request timed out", "Context failed to load: Lean REPL request timed out"):
            break
    if not baseline.get("valid"):
        status = "environment_failed" if baseline.get("error", "").startswith("Context failed to load:") else "baseline_failed"
        return {"name": case["name"], "status": status, "valid": False, "baseline": baseline}, None
    compiler.repl.timeout = max(settings.LEAN_TIMEOUT_SECONDS, settings.LEAN_TIMEOUT_PER_REFERENCE * seconds)
    log("lean_timeout", seconds=round(compiler.repl.timeout), reference_seconds=round(seconds, 1))
    candidates = Candidates(out, case["reference_proof"], baseline)
    scorer = scorer(compiler, candidates) if scorer else CandidateScorer(compiler, candidates, job["environments_config"])
    baseline_score = scorer.run("candidate0")
    log("score_reference", result=baseline_score)
    (out / "startup_ready").touch()   # release run.py's startup slot before the model loop
    optimizer = ProofOptimizer(compiler, scorer, candidates)
    trace_profiler = TraceProfiler(compiler)   # the hotspots shown to the model

    # The model's tools (lean_search only when its server answered the health check).
    tools = {t.name: t for t in ((LeanSearchTool(),) if lean_search else ()) + (
        SearchProjectTool(compiler), compiler, LeanEditTool(compiler, out, candidates), LeanInspectTool(compiler),
        LeanTryTool(compiler), LeanInspectNameTool(compiler.repl), ReadFileTool(out), WriteFileTool(out))}
    specs = [tool.spec() for tool in tools.values()]
    messages = [
        {"role": "system", "content": system_prompt("discovery")},
        {"role": "user", "content": json.dumps({
            "statement": case["statement"], "reference_proof": case["reference_proof"],
            "context_tail": case["context"][-12000:], "baseline": baseline, "baseline_score": baseline_score,
            **candidates.feedback()}, ensure_ascii=False)},
    ]
    log("input", messages=messages, tools=specs)
    model = job["model"]
    phase, phase_transition, rebuilds = "discovery", None, []
    previous_input, reminded = None, False      # last reply's input size; whether the notes reminder was sent
    status, failure = "verified_reference", None
    shortened, last_hotspots = set(), [None]

    # this is for: one user message from the runner (Anthropic-style APIs accept no system message mid-conversation).
    def control(content, step):
        messages.append({"role": "user", "content": content})
        log("control", step=step, content=content)

    # this is for: steps 3-4: replacing the conversation with a checkpoint, in the same phase (context too long) or
    # switching to refinement. Before that: check stray drafts, score, heartbeat and length pass on the best proof,
    # profile the best proof. Returns the new conversation's estimated size.
    def rebuild(target, reason, step):
        nonlocal messages, previous_input, phase, phase_transition
        check_unchecked_drafts(out, compiler, candidates, log, step)
        score_pending_candidates(candidates, scorer, log)
        heartbeat_pass(candidates, optimizer, scorer, compiler, log, step, settings.HEARTBEAT_PASS_AT_REBUILD_SECONDS)
        length_pass(candidates, scorer, compiler, log, step, settings.LENGTH_PASS_AT_REBUILD_SECONDS,
                    f"before {target} rebuild ({reason})", shortened)
        checkpoint_path = f"handoff/{target}_step_{step:03d}.json"
        hotspots = main_hotspots(candidates, trace_profiler, log, step, seconds=settings.CHECKPOINT_HOTSPOTS_SECONDS)
        saved = checkpoint(case, candidates, read_events(out), step, checkpoint_path, hotspots)
        saved["phase"] = target
        messages, fresh_bound, omitted = rebuilt_messages(saved, specs, target)
        (out / checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
        (out / checkpoint_path).write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n")
        context = previous_input["input_tokens"] if previous_input else None
        previous_input = None
        record = {"step": step, "checkpoint_path": checkpoint_path, "prompt_bound": fresh_bound,
                  "checkpoint_target_exceeded": fresh_bound > settings.CHECKPOINT_MAX_TOKENS,
                  "omitted_material": omitted}
        if target != phase:
            phase_transition = record
            log("phase_transition", from_phase=phase, to_phase=target, messages=messages, **record)
            print(f"[phase] {case['name']}: refinement after step {step}; fresh input bound {fresh_bound}.", flush=True)
        else:
            log("context_rebuild", phase=target, reason=reason, previous_input_tokens=context, messages=messages, **record)
            print(f"[phase] {case['name']}: rebuilt the {target} context after step {step} ({context} input tokens).",
                  flush=True)
        rebuilds.append({"phase": target, "reason": reason, **record})
        phase = target
        return fresh_bound

    # this is for: running one tool call of the model and returning what the model gets back (step 2): the tool's
    # result, plus a check of a written draft, the new candidate's score, the hotspots of a new best proof, or names
    # similar to an unknown identifier.
    def run_tool(call, later_calls, step, call_index):
        started = time.monotonic()
        name = call["function"]["name"]
        if name not in tools and "<|" in name:          # chat-template leakage in the tool name
            name = name.split("<|", 1)[0]
        compiler.repl.exchanges = [] if name in REPL_TOOLS else None
        compiled_proof, malformed, view_name, written = None, False, name, None
        try:
            try:
                arguments = json.loads(call["function"]["arguments"])
            except (TypeError, ValueError) as error:
                malformed = True
                raise ValueError(f"Tool arguments must be one JSON object; this call was not run ({error}).")
            if not isinstance(arguments, dict):
                malformed = True
                raise ValueError("Tool arguments must be one JSON object; this call was not run.")
            if name not in tools:
                raise ValueError(f"{name} is not an available tool; use one of the listed tools.")
            result = tools[name].run(**arguments)
            if (name == "write_file" and result.get("ok") and result["path"].endswith(".lean")
                    and not checked_in_reply(later_calls, result["path"])):
                # A written .lean draft is checked at once (otherwise the model spends its next reply on it).
                written = {key: result[key] for key in ("path", "lines", "replaced")}
                compiler.repl.exchanges = []
                result = tools["lean_compile"].run(proof_path=written["path"])
                compiled_proof, view_name = compiler.last_proof, "lean_compile"
            if name in CHECK_TOOLS and name != "lean_try":
                compiled_proof = compiler.last_proof
        except (KeyError, ValueError, TypeError) as error:
            result = {"ok": False, "error": str(error)}
        if name == "lean_try" and name in tools:
            tools[name].finish_apply(result, candidates, lambda cid: score_checked(candidates, scorer, cid),
                                     step, f"step_{step:03d}_{call_index:02d}")
        if name != "read_file":
            result = prepare_result(result, out, f"step_{step:03d}_{call_index:02d}", title=f"Step {step}: {name}",
                                    exchanges=compiler.repl.exchanges)
        if written is not None:
            result = {"written": written, **result}
        if compiled_proof is not None:
            result.update(candidates.record(compiled_proof, result, step=step))
            if result.get("valid"):
                result.update(score_checked(candidates, scorer, result["candidate_id"]))
        compiler.repl.exchanges = None
        new_best = ((compiled_proof is not None or name == "lean_try") and result.get("valid") and candidates.best is not None
                    and candidates.best["candidate_id"] == result.get("candidate_id"))
        if new_best and candidates.best["candidate_id"] != last_hotspots[0]:
            # The runner profiles each new best; its slowest tactics or blocks go back with this result.
            found = main_hotspots(candidates, trace_profiler, log, step,
                                  seconds=settings.HOTSPOTS_ON_NEW_BEST_SECONDS, top_k=3)
            if found:
                last_hotspots[0] = found["candidate_id"]
                result["best_hotspots"] = [{k: h[k] for k in ("line", "end_line", "tactic", "share_pct")}
                                           for h in found["hotspots"]]
                result["best_length_regions"] = found["length_regions"]
        if result.get("valid") is False and view_name in CHECK_TOOLS:
            hints = similar_names(tools["search_project"], json.dumps(result, ensure_ascii=False))
            if hints:
                result["similar_names"] = hints
        log("tool", step=step, call=call, result=result, elapsed_seconds=time.monotonic() - started)
        if malformed:
            call["function"]["arguments"] = "{}"  # servers reject a history whose tool arguments are not JSON
        return {"role": "tool", "tool_call_id": call["id"],
                "content": json.dumps(model_view(view_name, result), ensure_ascii=False)}

    # 2-4. The model loop, once the model server answers (it may still be loading when the problem starts).
    if client is not None:
        wait_for_server(client, log, stop_time(job))
    step, first_request = 0, None   # first_request: when the first model request went out (for the run's timeline)
    while client is not None:
        step += 1
        prompt_bound = input_token_bound(messages, specs, previous_input)
        if prompt_bound > settings.MAX_INPUT_TOKENS:
            status = "context_limit"
            log("stop", step=step, status=status, prompt_bound=prompt_bound)
            break
        stopped = limit_reached(job, step)
        if stopped:
            status = stopped
            log("stop", step=step, status=status)
            print(f"[stop] {case['name']}: {stopped} before request {step}; selecting locally.", flush=True)
            break
        log("request", step=step, phase=phase, prompt_bound=prompt_bound)
        first_request = first_request or time.time()
        try:
            raw = request(client, {"model": model["model"], "messages": messages, "tools": specs,
                                   "tool_choice": "auto", "max_tokens": model["max_tokens"],
                                   "extra_body": model["extra_body"]}, log, step, case["name"])
            log("response", step=step, response=raw)
            usage = raw.get("usage") or {}
            inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
            choice = raw["choices"][0]
            if choice.get("error") or choice.get("finish_reason") == "error" or raw.get("error"):
                status, failure = "api_or_response_error", str(choice.get("error") or raw.get("error") or "finish_reason=error")
                log("provider_error", step=step, error=failure)
                break
            previous_input = {"input_tokens": inputs, "message_count": len(messages), "tools": specs}
            # The reply goes back into the history without its thinking text (it would fill the context in ~15 steps).
            message = {k: v for k, v in choice["message"].items() if k in {"role", "content", "tool_calls"}}
            message["role"] = "assistant"
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                if isinstance(function.get("name"), str) and "<|" in function["name"]:
                    function["name"] = function["name"].split("<|", 1)[0]
            messages.append(message)
            calls = message.get("tool_calls") or []
            if not isinstance(calls, list) or len(calls) > settings.MAX_TOOL_CALLS_PER_REPLY:
                raise ValueError("Too many or invalid tool calls")
            for index, call in enumerate(calls, 1):
                messages.append(run_tool(call, calls[index:], step, index))

            # Context control (the history only grows between rebuilds, so the server's prefix cache keeps working).
            context = previous_input["input_tokens"]
            switch = phase == "discovery" and time_to_refine(job, case["name"], step)
            nudged = False
            if switch or (context >= settings.REBUILD_CONTEXT_TOKENS and reminded):
                rebuild("refinement" if switch else phase, "time" if switch else "context", step)
                reminded, nudged = False, True
                # The checkpoint target is soft; the next request still checks the hard input limit.
            elif context >= settings.NOTES_REMINDER_AT * settings.REBUILD_CONTEXT_TOKENS and not reminded:
                reminded, nudged = True, True
                control(NOTES_REMINDER, step)
            if not calls and not nudged:
                action = "exploring useful proof routes" if phase == "discovery" else "refining the main route or its backup"
                control(f"Continue {action} with tool calls. Nobody reads text-only replies, and they spend "
                        f"budget without a check.{best_summary(candidates)} Try a different or larger change "
                        f"next; the runner stops requests and selects the final proof locally.", step)
        except Exception as error:
            status, failure = "api_or_response_error", str(error)
            log("error", step=step, error_type=type(error).__name__, error=str(error))
            break

    # 5. End of the problem: last drafts and scores, the final passes (not in check-only mode), version checks of
    # the top candidates in every Lean version, and selection.
    times = {"first_request": first_request, "requests_stopped": time.time() if first_request else None}
    # Reply-cap tests get the same finalization allowance as deadline-based runs.
    end = job.get("deadline_unix")
    if end is None:
        end = time.time() + 60 * settings.FINALIZE_MARGIN_MINUTES
    deadline = time.monotonic() + max(0, end - time.time() - settings.FINAL_SAVE_MARGIN_SECONDS)
    compiler.repl.deadline = deadline
    check_unchecked_drafts(out, compiler, candidates, log, step, deadline=deadline)
    score_pending_candidates(candidates, scorer, log, deadline=deadline)
    if client is not None:
        seconds = min(settings.FINAL_HEARTBEAT_PASS_SECONDS, max(0, deadline - time.monotonic()))
        heartbeat_pass(candidates, optimizer, scorer, compiler, log, step, seconds)
        seconds = min(settings.FINAL_LENGTH_PASS_SECONDS, max(0, deadline - time.monotonic()))
        length_pass(candidates, scorer, compiler, log, step, seconds, "final", shortened)
    verify_top_versions(candidates, scorer, log, deadline=deadline)
    if time.monotonic() >= deadline:
        log("finalization_deadline", save_margin_seconds=settings.FINAL_SAVE_MARGIN_SECONDS)
    selection = candidates.select_best()
    log("selection", result=selection)
    entry = candidates.get(selection["candidate_id"])
    result = {"name": case["name"], "status": status, "valid": selection["ok"], "metrics": entry.get("metrics") or {},
              "baseline_metrics": candidates.entries[0].get("metrics"), "baseline": baseline, "final": selection,
              "candidate_count": len(candidates.entries) - 1, "selected_candidate_id": entry["candidate_id"],
              "phase": phase, "phase_transition": phase_transition, "rebuilds": rebuilds, "times": times}
    if failure:
        result["error"] = failure
    proof = final_declaration(case, candidates.proof(entry["candidate_id"])) if result["valid"] else None
    return result, proof


# this is for: the process entry (python -m agent.runner JOB.json): start the model client and the Lean REPL for the
# problem's context, run it, and write result.json and proof.lean.
def main():
    job = json.loads(Path(sys.argv[1]).read_text())
    out = Path(job["out"])
    out.mkdir(parents=True, exist_ok=True)
    case, environment = job["problem"], job["environment"]
    log = RunLog(out)
    log("job", job={k: v for k, v in job.items() if k != "problem"})
    client, lean_search = None, False
    if not job.get("check_only"):
        client = make_client(job["model"])
        health = check_lean_search_health()
        for wait in (15, 30):   # many problems start together and can trip the search server's rate limit
            if health["ok"]:
                break
            time.sleep(wait)
            health = check_lean_search_health()
        log("lean_search_health", result=health)
        lean_search = health["ok"]
        if not lean_search:
            print(f"{case['name']}: LeanSearch is not answering; running without the lean_search tool.", flush=True)
    with PersistentLeanRepl(Path(environment["project_root"]), ["lake", "env", environment["repl_bin"]],
                            case["context"], timeout=settings.LEAN_TIMEOUT_SECONDS,
                            startup_timeout=settings.LEAN_STARTUP_SECONDS) as repl:
        result, proof = run_problem(case, job, LeanCompileTool(case, repl), client, log, out, lean_search)
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if proof is not None:
        (out / "proof.lean").write_text(proof + "\n")
    print(f"{case['name']}: {result['status']}", flush=True)
    if client is not None:
        client.close()
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
