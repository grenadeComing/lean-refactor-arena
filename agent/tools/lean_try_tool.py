# File: the lean_try tool: probe snippets at a tactic state, or check complete replacements for one source span.
# With apply_to, the runner scores every checked replacement and writes the best comparable valid candidate.

import textwrap

from .base_tool import BaseTool
from .lean_compile_tool import LeanCompileTool
from .lean_edit_tool import workspace_draft
from ..lean.repl import ReplError, response_errors
from ..tool_output import clip, goal_brief, prepare_result


# this is for: the short result of one snippet: closed or not, remaining goals, first error, Lean's suggestions.
def attempt_brief(attempt):
    item = {"tactic": clip(attempt["tactic"], 200), "ok": attempt["ok"],
            "goals_closed": attempt["goals_closed"]}
    if attempt["goals"] and not attempt["goals_closed"]:
        item["goals"] = goal_brief(attempt["goals"], 800)
    if attempt["errors"]:
        item["error"] = clip(attempt["errors"][0].get("data", ""), 600)
    suggestions = [clip(m.get("data", ""), 400) for m in attempt["messages"]
                   if "Try this" in str(m.get("data", ""))]
    if suggestions:
        item["suggestions"] = suggestions[:2]
    if attempt["backend_error"]:
        item["backend_error"] = True
    return item


# this is for: replacing a span of the proof with new text, keeping its indentation.
def replace_span(proof: str, start: dict, end: dict, text: str) -> str:
    lines = proof.splitlines()
    (l1, c1), (l2, c2) = (start["line"], start["column"]), (end["line"], end["column"])
    if not 1 <= l1 <= l2 <= len(lines) or c1 < 0 or (l1 == l2 and c2 < c1):
        raise ValueError("The tactic position is outside the proof.")
    new = textwrap.dedent(text).strip("\n").splitlines() or [""]
    new = [new[0]] + [" " * c1 + line if line.strip() else "" for line in new[1:]]
    new[0] = lines[l1 - 1][:c1] + new[0]
    new[-1] += lines[l2 - 1][c2:]
    return "\n".join(lines[:l1 - 1] + new + lines[l2:]).strip()


# this is for: trying tactics in the proofs of one problem.
class LeanTryTool(BaseTool):
    name = "lean_try"
    description = (
        "Try several tactic snippets independently from the same pre-tactic state, selected by tactic_index "
        "from lean_inspect or by proof line. Empty proof inputs are treated as omitted; omit both to use the "
        "reference. brief.attempts summarizes remaining goals, errors and Try this suggestions. With apply_to, "
        "each replacement is checked as a complete proof, saved and scored. The best comparable valid "
        "replacement is written to the draft; if none can be ranked, the draft is unchanged. At most 4 snippets."
    )
    parameters = {
        "type": "object",
        "properties": {
            "tactic_index": {"type": "integer", "description": "Index returned by lean_inspect for this exact proof."},
            "line": {"type": "integer", "minimum": 1,
                     "description": "Instead of tactic_index: proof line (1 is by). Selects the last tactic starting "
                                    "on that line, e.g. the one after a bullet or =>."},
            "candidates": {
                "type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "string"},
                "description": "One or more tactics without an outer by; newlines and semicolons are supported, e.g. exact? or intro h; exact h.",
            },
            "proof": {"type": "string", "description": "Same complete by-proof used for inspection; defaults to reference."},
            "proof_path": {"type": "string", "description": "File holding the same by-proof used for inspection; inspect again after editing it."},
            "apply_to": {"type": "string",
                         "description": "Optional draft such as workspace/main.lean. Check and score every complete replacement "
                                        "and write the best comparable valid proof. The draft stays unchanged if none "
                                        "is valid and scored. No local goal-equivalence requirement."},
        },
        "required": ["candidates"],
        "additionalProperties": False,
    }

    # this is for: the compile tool.
    def __init__(self, compiler: LeanCompileTool):
        self.compiler = compiler
        self.checked_proofs, self.apply_path = [], None

    # this is for: the tactic that starts on a given proof line (the innermost one written there).
    def tactic_on_line(self, tactics, line):
        starts = [(index, tactic) for index, tactic in enumerate(tactics)
                  if isinstance(tactic.get("pos"), dict) and isinstance(tactic.get("endPos"), dict)
                  and self.compiler.proof_position(tactic["pos"])["line"] == line]
        if not starts:
            return None
        return max(starts, key=lambda item: (item[1]["pos"]["column"],
                                             -item[1]["endPos"]["line"], -item[1]["endPos"]["column"]))[0]

    # this is for: locating the source span, then probing a state or checking complete replacement proofs.
    def run(self, tactic_index: int | None = None, candidates: list[str] | None = None, proof: str | None = None,
            proof_path: str | None = None, line: int | None = None, apply_to: str | None = None) -> dict:
        # Batch checks are recorded by finish_apply, never through the single last_proof slot.
        self.compiler.last_proof = None
        self.checked_proofs, self.apply_path = [], None
        attempts = []
        if (not isinstance(candidates, list) or not 1 <= len(candidates) <= 4
                or not all(isinstance(c, str) and c.strip() for c in candidates)):
            return {"ok": False, "error": "candidates must contain 1-4 non-empty tactic strings."}
        try:
            proof = self.compiler.resolve_proof(proof, proof_path, default_reference=True)
            # Recollect states so REPL restarts between tool calls cannot stale an ID.
            response = self.compiler.elaborate(proof)
            tactics = response.get("tactics", [])
            if tactic_index is None:
                if type(line) is not int:
                    return {"ok": False, "error": "Provide tactic_index from lean_inspect, or a proof line."}
                tactic_index = self.tactic_on_line(tactics, line)
                if tactic_index is None:
                    return {"ok": False, "error": f"No tactic starts on proof line {line}; inspect the proof."}
            if not 0 <= tactic_index < len(tactics):
                return {"ok": False, "error": "Unknown tactic_index; inspect this proof first."}
            target = tactics[tactic_index]
            selected = {"tactic_index": tactic_index, "line": self.compiler.proof_position(target["pos"])["line"],
                        "tactic": clip(target.get("tactic", ""), 300)}
            if apply_to is not None and (not isinstance(apply_to, str) or apply_to.strip()):
                return self.apply(proof, target, selected, candidates, apply_to)
            state = target.get("proofState")
            if state is None:
                return {"ok": False, "error": "This REPL did not return a proofState for the tactic."}
            for candidate in candidates:
                # REPL parses one tactic; a single first alternative accepts a tactic sequence.
                sequence = "first\n| " + candidate.replace("\n", "\n  ")
                result = self.compiler.repl.send({"tactic": sequence, "proofState": state})
                errors = response_errors(result)
                attempts.append({
                    "tactic": candidate,
                    "ok": not errors,
                    "goals_closed": not errors and result.get("goals") == [] and not result.get("sorries"),
                    "goals": result.get("goals"),
                    "messages": result.get("messages", []),
                    "errors": errors,
                    "backend_error": any("internal exception" in str(error.get("data", "")) for error in errors),
                    "sorries": result.get("sorries", []),
                })
            result = {"ok": True, "tactic_index": tactic_index, "attempts": attempts,
                      "backend_error_count": sum(attempt["backend_error"] for attempt in attempts),
                      "brief": {"tactic": selected, "attempts": [attempt_brief(attempt) for attempt in attempts]}}
            if result["backend_error_count"]:
                result["hint"] = ("REPL tactic replay raised an internal exception for some attempts; "
                                  "this does not establish that those tactics are invalid. Test the intended edit "
                                  "in a complete proof with lean_compile to get ordinary compiler feedback.")
            return result
        except (ReplError, OSError, ValueError, TimeoutError) as error:
            return {"ok": False, "error": str(error), "attempts": attempts}

    # this is for: checking every complete replacement against the same base, without mutating the draft.
    # The runner must call finish_apply before returning the tool result to the model.
    def apply(self, proof, target, selected, snippets, apply_to):
        if self.compiler.directory is None:
            raise ValueError("apply_to requires this question's run directory.")
        if not isinstance(apply_to, str):
            raise ValueError("apply_to must be a draft path under workspace/.")
        self.apply_path = workspace_draft(self.compiler.directory, apply_to)
        result = {"ok": True, "brief": {"mode": "whole_proof", "tactic": selected}}
        try:
            for index, snippet in enumerate(snippets):
                edited = replace_span(proof, self.compiler.proof_position(target["pos"]),
                                      self.compiler.proof_position(target["endPos"]), snippet)
                checked = self.compiler.run(proof=edited)
                self.checked_proofs.append((index, snippet, edited, checked))
        finally:
            self.compiler.last_proof = None
        return result

    # this is for: recording/scoring all batch checks and applying only the highest-ranked measured valid proof.
    # score_candidate uses the runner's ordinary scorer; ranking keeps unknown version results unknown.
    def finish_apply(self, result, candidates, score_candidate, step, label):
        if not self.checked_proofs:
            return
        checked_proofs, self.checked_proofs = self.checked_proofs, []
        rows, saved = [], {}
        for index, snippet, proof, check in checked_proofs:
            check = prepare_result(check, self.compiler.directory, f"{label}_attempt_{index + 1}", exchanges=[])
            record = candidates.record(proof, check, step=step)
            if check.get("valid"):
                record.update(score_candidate(record["candidate_id"]))
            saved[record["candidate_id"]] = (index, proof, check, record)
            row = {"attempt": index, "tactic": clip(snippet, 200), "valid": bool(check.get("valid")),
                   "candidate_id": record["candidate_id"], "proof_path": record["proof_path"],
                   "output_path": check.get("output_path")}
            if record.get("score") is not None:
                row["score"] = record["score"]
            if not check.get("valid"):
                row["error"] = clip(check.get("error") or (check.get("brief", {}).get("errors") or [{}])[0]
                                    .get("message", "The complete proof did not check."), 600)
                if check.get("brief", {}).get("goal_at_first_error"):
                    row["goal_at_first_error"] = check["brief"]["goal_at_first_error"]
            rows.append(row)
        result.setdefault("brief", {}).update(mode="whole_proof", attempts=rows)
        result.update(candidates.feedback())
        ranked, basis = candidates.ranking(candidate_ids=set(saved))
        if not ranked:
            result["brief"]["applied"] = {"applied": False,
                "reason": "No valid replacement has a comparable measured score; the draft is unchanged."}
            if not any(row["valid"] for row in rows):
                result["valid"] = False
            self.compiler.last_proof = None
            return
        index, proof, check, record = saved[ranked[0]["candidate_id"]]
        result.update(record, valid=True)
        result.update(candidates.feedback())
        result["brief"]["applied"] = {"applied": False, "attempt": index, "selection_basis": basis,
                                      "path": str(self.apply_path.relative_to(self.compiler.directory))}
        try:
            self.apply_path.parent.mkdir(parents=True, exist_ok=True)
            self.apply_path.write_text(proof + "\n", encoding="utf-8")
            result["brief"]["applied"]["applied"] = True
        except OSError as error:
            result.update(ok=False, error=str(error))
        finally:
            self.compiler.last_proof = None
