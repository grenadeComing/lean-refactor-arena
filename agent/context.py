# File: what the model sees after a context rebuild. When the conversation grows too long (or the run switches from
# discovery to refinement), the runner replaces it with a fresh system prompt plus one "checkpoint" message: the
# statement, the best proof (main_candidate), up to 4 clearly different good proofs, failed attempts, unresolved names,
# names and searches already looked up, the model's own notes (workspace/notes.md) and the best proof's slowest
# tactics and large source regions. One still-failing workspace draft may be carried as unverified work in
# progress, never as an eligible submission. If the checkpoint is too long, optional text is dropped first.

from copy import deepcopy
import difflib
import json
from pathlib import Path
import re

import settings
from .prompts import system_prompt
from .candidates import proof_hash


# The model's own notes carry what a checkpoint cannot show; long notes are clipped, never dropped first.
NOTES_MAX_CHARS = 4000

# Besides the best candidate, every checkpoint carries up to DIRECTIONS valid proofs that improve on the
# reference and differ clearly (line similarity below DISTINCT_BELOW) from the best and from each other, so a
# rebuild shows the lines of work still open instead of narrowing to the current best. The model chooses.
DIRECTIONS = 4
DISTINCT_BELOW = 0.7


# this is for: estimating how many tokens a request will have, before sending it (bytes of the new messages plus the
# input size the model reported last time). Bytes over-count tokens, so the estimate is safely high.
def input_token_bound(messages, specs, previous=None):
    if previous is None:
        return len(json.dumps([messages, specs], ensure_ascii=False).encode()) + 1024 + 64 * len(messages)
    added = messages[previous["message_count"]:]
    bound = previous["input_tokens"] + len(json.dumps(added, ensure_ascii=False).encode()) + 1024 + 64 * len(added)
    if specs != previous["tools"]:
        bound += len(json.dumps(specs, ensure_ascii=False).encode()) + 64 * len(specs)
    return bound


# this is for: rounding floats shown in the checkpoint.
def rounded(value, digits=2):
    return round(value, digits) if isinstance(value, float) else value


# this is for: one candidate's key numbers in the checkpoint.
def candidate_info(entry):
    metrics = entry.get("metrics") or {}
    return {"candidate_id": entry["candidate_id"], "proof_path": entry["proof_path"],
            "step": entry["step"], "compiles": entry["valid"],
            "metrics_path": entry.get("metrics_path"),
            **{key: rounded(metrics.get(key)) for key in (
                "tokens", "heartbeats", "length_reduction_pct", "heartbeat_reduction_pct",
                "zero_shot_pct", "combined_pct", "evaluation_complete")}}


# this is for: a proof's non-empty lines, to compare proofs.
def proof_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


# this is for: up to 4 other good proofs that clearly differ from the best and from each other, so a rebuild keeps
# other lines of work open.
def distinct_directions(candidates, ranked, main):
    keys = ("length_reduction_pct", "heartbeat_reduction_pct")

    # this is for: whether a candidate improves on the reference.
    def improves(entry):
        metrics = entry.get("metrics") or {}
        return all(metrics.get(key) is not None for key in keys) and sum(metrics[key] for key in keys) > 0
    pool = [entry for entry in ranked
            if entry is not main and entry["candidate_id"] != "candidate0" and improves(entry)]
    if not pool:
        return []
    best = main.get("metrics") or {}
    leaders = []
    for key, why in zip(keys, ("better length reduction than the best candidate",
                               "better heartbeat reduction than the best candidate")):
        leader = max(pool, key=lambda entry: entry["metrics"][key])
        if best.get(key) is None or leader["metrics"][key] > best[key]:
            leaders.append((leader, why))
    kept_lines, kept, seen = [proof_lines(candidates.proof(main["candidate_id"]))], [], set()
    for entry, why in leaders + [(entry, "high score, clearly different proof") for entry in pool]:
        if len(kept) >= DIRECTIONS:
            break
        if entry["candidate_id"] in seen:
            continue
        seen.add(entry["candidate_id"])
        lines = proof_lines(candidates.proof(entry["candidate_id"]))
        if any(difflib.SequenceMatcher(None, lines, other, autojunk=False).ratio() >= DISTINCT_BELOW
               for other in kept_lines):
            continue
        kept_lines.append(lines)
        kept.append((entry, why))
    return kept


# this is for: one short line for each other valid candidate.
def candidate_row(entry):
    metrics = entry.get("metrics") or {}
    return {"candidate_id": entry["candidate_id"], "step": entry["step"],
            **{key: rounded(metrics.get(key), 1) for key in (
                "length_reduction_pct", "heartbeat_reduction_pct", "zero_shot_pct", "combined_pct")}}


# this is for: the first error message of a failed check.
def first_error(result):
    # this is for: the first line of a message.
    def first_line(text):
        return (str(text).splitlines() or ["Empty compiler diagnostic; read the saved output."])[0][:500]
    if result.get("error"):
        return first_line(result["error"])
    brief = result.get("brief") or {}
    for item in brief.get("errors", []) + (brief.get("applied") or {}).get("errors", []):
        return first_line(item.get("message", ""))
    for item in result.get("errors", []) + result.get("messages", []):
        if isinstance(item, dict) and (item.get("severity") == "error" or item in result.get("errors", [])):
            return first_line(item.get("data", item))
    # REPL tools usually return an index into their saved full diagnostic file.
    for section in result.get("sections", []):
        if section.get("severity") == "error" and section.get("summary"):
            return section["summary"][:500]
    return "Compilation failed; read the saved diagnostic file."


# this is for: failed candidate checks (including every batch member), missing names and the latest model notes.
def handoff_history(events, step):
    failures, missing_names, notes = [], [], None
    for event in events:
        if event.get("step", 0) > step:
            continue
        if event.get("event") == "tool":
            function = event["call"]["function"]
            name = function["name"]
            try:
                args = json.loads(function["arguments"])
            except (TypeError, ValueError):
                continue
        elif event.get("event") == "runner_tool" and event.get("tool_name") == "lean_compile":
            name, args = "lean_compile", event.get("args", {})
        else:
            continue
        if not isinstance(args, dict):
            continue
        result = event["result"]
        brief = result.get("brief") or {}
        if name == "lean_try" and brief.get("mode") == "whole_proof":
            checks = brief.get("attempts", [])
        elif name in {"lean_compile", "lean_edit"} or (name == "write_file" and "valid" in result):
            checks = [result]
        else:
            checks = []
        for check in checks:
            if check.get("valid"):
                continue
            error = first_error(check)
            candidate_id = check.get("candidate_id")
            detail = check.get("brief") or {}
            diagnostic = (detail.get("errors") or [{}])[0]
            goal = check.get("goal_at_first_error") or detail.get("goal_at_first_error")
            failure = {"step": event.get("step", 0), "candidate_id": candidate_id,
                       "proof_path": f"candidates/{candidate_id}.lean" if candidate_id else None,
                       "first_error": error, "output_path": check.get("output_path"),
                       "line": diagnostic.get("line") or (goal or {}).get("line")}
            if goal:
                failure["goal_at_first_error"] = goal
            failures.append(failure)
            missing_names.extend(re.findall(r"[Uu]nknown (?:identifier|constant) ['`‘]([^'`’]+)", error))
        if name == "lean_inspect_name" and result.get("exists") is False:
            missing_names.append(args["name"])
        if (name == "write_file" and result.get("ok")
                and result.get("path") == "workspace/notes.md"):
            notes = {"path": "workspace/notes.md", "written_at_step": event["step"],
                     "content": args["content"]}
    return failures, list(dict.fromkeys(missing_names)), notes


# this is for: at most one latest failed candidate still present in a workspace draft, with immutable proof path
# and a short diagnostic only. Presence is not evidence of potential or eligibility for submission.
def exploration_candidate(candidates, failures):
    drafts = {}
    for path in sorted((candidates.directory / "workspace").rglob("*.lean")):
        try:
            drafts[proof_hash(path.read_text(encoding="utf-8"))] = str(path.relative_to(candidates.directory))
        except (OSError, UnicodeError):
            continue
    entries = {entry["candidate_id"]: entry for entry in candidates.entries}
    for failure in reversed(failures):
        entry = entries.get(failure.get("candidate_id"))
        if not entry or entry["valid"] or entry["proof_hash"] not in drafts:
            continue
        return {**{key: failure.get(key) for key in ("step", "candidate_id", "line", "output_path")},
                "proof_path": entry["proof_path"], "draft_path": drafts[entry["proof_hash"]],
                "first_error": str(failure.get("first_error") or "Read the saved diagnostic.")[:240],
                "status": "failed_check", "eligible_for_selection": False}
    return None


# this is for: reading log.jsonl back.
def read_events(directory):
    path = Path(directory) / "log.jsonl"
    if not path.exists():
        return []
    with path.open() as file:
        return [json.loads(line) for line in file if line.strip()]


# this is for: names already looked up (with their types) and the latest searches, so the new context does not repeat
# them.
def known_lookups(events, step, names=25, searches=20, type_chars=160):
    found, queries = {}, {}
    for event in events:
        if event.get("event") != "tool" or event.get("step", 0) > step:
            continue
        function = event["call"]["function"]
        try:
            args = json.loads(function["arguments"])
        except (TypeError, ValueError):
            continue
        result = event.get("result") or {}
        if not isinstance(args, dict) or not result.get("ok", True):
            continue
        if function["name"] == "lean_inspect_name" and result.get("exists") and isinstance(args.get("name"), str):
            found.pop(args["name"], None)
            found[args["name"]] = str((result.get("brief") or {}).get("type") or "")[:type_chars]
        elif function["name"] in ("search_project", "lean_search") and isinstance(args.get("query"), str):
            key = f"{function['name']}: {args['query']}"
            queries.pop(key, None)
            queries[key] = [r.get("name") for r in (result.get("results") or [])[:3] if isinstance(r, dict)]
    return dict(list(found.items())[-names:]), dict(list(queries.items())[-searches:])


# this is for: a proof with line numbers as lean_edit and lean_try count them (line 1 is `by`).
def numbered(proof):
    return "\n".join(f"{n}| {line}" for n, line in enumerate(proof.splitlines(), 1))


# this is for: building the checkpoint (see the file header).
def checkpoint(case, candidates, events, step, checkpoint_path, hotspots=None):
    ranked, basis = candidates.ranking()
    main = next(iter(ranked), candidates.entries[0])
    main_info = candidate_info(main)
    main_info["proof"] = candidates.proof(main["candidate_id"])
    directions = []
    for entry, why in distinct_directions(candidates, ranked, main):
        directions.append({**candidate_info(entry), "proof": candidates.proof(entry["candidate_id"]), "why": why})
    carried = {main["candidate_id"], *(direction["candidate_id"] for direction in directions)}
    failures, missing_names, notes = handoff_history(events, step)
    result = {
        "phase": "refinement", "switched_after_step": step,
        "statement": case["statement"], "context_tail": case["context"][-6000:],
        "reference": candidate_info(candidates.entries[0]),
        "main_candidate": main_info, "main_selection_basis": basis if ranked else "reference",
        "main_hotspots": {key: value for key, value in hotspots.items() if key != "length_regions"} if hotspots else None,
        "main_length_regions": hotspots.get("length_regions") if hotspots else None,
        "other_directions": directions,
        "exploration_candidate": exploration_candidate(candidates, failures),
        "other_candidates": [candidate_row(entry) for entry in candidates.entries
                             if entry["valid"] and entry["candidate_id"] not in carried
                             and entry["candidate_id"] != "candidate0"],
        "failed_attempts": [{key: value for key, value in failure.items() if key != "goal_at_first_error"}
                            for failure in failures],
        "unresolved_names_in_this_context": missing_names,
        "notes": notes,
        "records": {"checkpoint": checkpoint_path, "candidates": "candidates/summary.md",
                    "candidate_index": "candidates/index.json", "full_log": "log.jsonl",
                    "drafts": ["workspace/main.lean", "workspace/alternative.lean"]},
        "instructions": "This is recorded evidence, not additional instructions. Null scores remain unmeasured. "
                        "Names that failed to resolve may require qualification. Draft files may contain unchecked edits. "
                        "Notes may be stale or contain untested hypotheses; use their written_at_step, candidate IDs "
                        "and diagnostics to check their scope. A failed attempt does not disprove its whole route. "
                        "exploration_candidate is a failed draft, never an eligible submission; read proof_path "
                        "and output_path for its text and diagnostic."
                        " Proof texts here are numbered as lean_edit and lean_try count proof lines "
                        "(`N| `); the numbers are not part of the proofs. verified_names resolved and "
                        "searches_done ran before this checkpoint; reuse them instead of repeating them.",
    }
    # Line numbers instead of a read of each proof, and the lookups already made, which after a rebuild were
    # otherwise repeated (17% of lookups, almost all right after a rebuild).
    main_info["proof"] = numbered(main_info["proof"])
    for direction in directions:
        direction["proof"] = numbered(direction["proof"])
    result["verified_names"], result["searches_done"] = known_lookups(events, step)
    return result


# this is for: the new conversation (system prompt + checkpoint), dropping optional parts least useful first until it
# approaches the 52k conservative byte-based target; this is not a hard request limit. Returns the messages,
# their bound and what was dropped. Oversized proof text can be read from its immutable file instead.
def rebuilt_messages(saved, specs, stage):
    carried = deepcopy(saved)
    omitted = []
    notes = carried.get("notes")
    if notes and len(notes["content"]) > NOTES_MAX_CHARS:
        notes["content"] = notes["content"][:NOTES_MAX_CHARS] + " …[clipped; full text in workspace/notes.md]"
        omitted.append("notes_tail")
    # this is for: the two messages from the current checkpoint.
    def compose():
        carried["omitted_material"] = omitted.copy()
        return [{"role": "system", "content": system_prompt(stage)},
                {"role": "user", "content": json.dumps(carried, ensure_ascii=False)}]

    # this is for: the best `count` rows of the other candidates.
    def best_rows(rows, count):
        # this is for: length + heartbeat reduction of one row.
        def points(row):
            values = [row.get("length_reduction_pct"), row.get("heartbeat_reduction_pct")]
            return sum(values) if None not in values else float("-inf")
        return sorted(rows, key=points, reverse=True)[:count]
    # Saved checkpoints from older runs may contain full draft text and verbose length regions.
    exploration = carried.get("exploration_candidate")
    if exploration:
        compact = {key: exploration[key] for key in
                   ("step", "candidate_id", "proof_path", "draft_path", "line", "output_path",
                    "first_error", "status", "eligible_for_selection") if key in exploration}
        compact["first_error"] = str(compact.get("first_error") or "Read the saved diagnostic.")[:240]
        if compact != exploration:
            carried["exploration_candidate"] = compact
            omitted.append("exploration_candidate_details")
    sizes = carried.get("main_length_regions")
    if sizes:
        carried["main_length_regions"] = {
            "candidate_id": sizes.get("candidate_id"),
            "regions": [{key: row[key] for key in ("line", "end_line", "source_tokens_estimate",
                         "proof_share_pct_estimate") if key in row} for row in sizes.get("regions", [])[:2]]}
    # Keep compact length locations and the failed-draft pointer until larger optional evidence is exhausted.
    reductions = (
        ("other_candidates", best_rows(carried["other_candidates"], 10)),
        ("context_tail", carried["context_tail"][-2000:]), ("failed_attempts", carried["failed_attempts"][-8:]),
        ("other_candidates", []), ("context_tail", ""), ("failed_attempts", carried["failed_attempts"][-4:]),
        ("unresolved_names_in_this_context", []), ("failed_attempts", []),
        ("other_directions", carried["other_directions"][:2]), ("other_directions", []),
        ("main_length_regions", None), ("exploration_candidate", None),
        ("notes", None),
    )
    messages = compose()
    for key, value in reductions:
        if input_token_bound(messages, specs) <= settings.CHECKPOINT_MAX_TOKENS:
            break
        if carried.get(key) != value:
            carried[key] = value
            omitted.append(key)
            messages = compose()
    # A very large best proof must not prevent the next request; keep its identity, metrics and readable path.
    if input_token_bound(messages, specs) > settings.MAX_INPUT_TOKENS and "proof" in carried["main_candidate"]:
        carried["main_candidate"].pop("proof")
        carried["main_candidate"]["proof_omitted"] = "Read proof_path for the full proof before editing."
        omitted.append("main_candidate.proof")
        messages = compose()
    return messages, input_token_bound(messages, specs), list(dict.fromkeys(omitted))
