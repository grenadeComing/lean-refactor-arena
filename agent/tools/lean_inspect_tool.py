# File: the lean_inspect tool: the tactics of a proof with the goal before each one (all of them saved to a file; the
# ones on a requested line returned directly).

import json

from .base_tool import BaseTool
from .lean_compile_tool import LeanCompileTool
from ..lean.repl import ReplError, response_errors
from ..tool_output import clip, goal_brief


# this is for: the tactics on one proof line (or the narrowest one around it), returned inline.
def line_brief(tactics, line, limit=6000):
    starting = [entry for entry in tactics if entry["pos"]["line"] == line]
    chosen = starting or sorted(tactics, key=lambda entry: entry["endPos"]["line"] - entry["pos"]["line"])[:1]
    selected, size = [], 0
    for entry in chosen:
        item = {"tactic_index": entry["tactic_index"], "line": entry["pos"]["line"],
                "tactic": clip(entry.get("tactic", ""), 300), "goals": goal_brief(entry.get("goals", ""), 1500)}
        size += len(json.dumps(item, ensure_ascii=False))
        if selected and size > limit:
            break
        selected.append(item)
    return {"tactics": selected, "matched": len(tactics)}


# this is for: inspecting the proofs of one problem.
class LeanInspectTool(BaseTool):
    name = "lean_inspect"
    description = (
        "Show tactics and their pre-tactic goals, including local hypotheses. "
        "Empty proof inputs are treated as omitted; omit both to inspect the reference. "
        "Use a returned tactic_index with lean_try on the same proof. "
        "Positions are relative to the stripped proof: by is on line 1; columns start at 0. "
        "With line, brief.tactics returns the matching tactics and their goals directly."
    )
    parameters = {
        "type": "object",
        "properties": {
            "proof": {"type": "string", "description": "Complete by-proof; defaults to the reference proof."},
            "proof_path": {"type": "string", "description": "Read a by-proof from this run directory instead of supplying proof text."},
            "line": {"type": "integer", "description": "Proof line number starting at 1 (the opening by). Omit line to inspect all tactics; do not pass 0."},
        },
        "required": [],
        "additionalProperties": False,
    }

    # this is for: the compile tool.
    def __init__(self, compiler: LeanCompileTool):
        self.compiler = compiler

    # this is for: the tool call: elaborate the proof and return its tactics and goals.
    def run(self, proof: str | None = None, line: int | None = None, proof_path: str | None = None) -> dict:
        try:
            proof = self.compiler.resolve_proof(proof, proof_path, default_reference=True)
            response = self.compiler.elaborate(proof)
            offset = len((self.compiler.case.get("declaration_prefix", "")
                          + self.compiler.case["statement"]).splitlines())
            tactics = []
            for index, tactic in enumerate(response.get("tactics", [])):
                entry = {k: v for k, v in tactic.items() if k != "proofState"}
                entry["tactic_index"] = index
                for key in ("pos", "endPos"):
                    entry[key] = self.compiler.proof_position(tactic[key])
                if line is None or entry["pos"]["line"] <= line <= entry["endPos"]["line"]:
                    tactics.append(entry)
            result = {
                "ok": True,
                "elaborated": not response_errors(response),
                "tactics": tactics,
                "messages": response.get("messages", []),
                "errors": response_errors(response),
                "message_line_offset": offset,
            }
            if line is not None:
                result["brief"] = line_brief(tactics, line)
            return result
        except (ReplError, OSError, ValueError, TimeoutError) as error:
            return {"ok": False, "error": str(error)}
