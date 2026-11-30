# File: the lean_compile tool: checks a full proof of the problem's theorem in its context. The runner saves a valid
# proof as a scored candidate; a failed one returns its first errors with the goal there.

import re
from pathlib import Path

from .base_tool import BaseTool
from ..lean.repl import ReplError, response_errors
from ..tool_output import clip, goal_brief


# Basic guard, not an OS sandbox. Use trusted projects/tactics or a container.
# `unsafe` is allowed: it is also aesop's rule kind (`aesop (add unsafe ...)`, used by a final reference proof); unsafe
# declarations stay impossible because declarations are banned, and the axiom audit still runs.
FORBIDDEN = re.compile(
    r"\b(sorry|sorryAx|admit|axiom|unsafeCast|native_decide|ofReduceBool|ofReduceNat|"
    r"run_tac|run_elab|run_cmd|elab|elab_rules|macro|macro_rules|syntax|notation|"
    r"initialize|extern|implemented_by|import|prelude|theorem|lemma|def|opaque|"
    r"instance|attribute|namespace|section|end|set_option)\b|\b(IO|System|Lean)\s*\.|^\s*#\w|```",
    re.MULTILINE,
)


# this is for: the proof without comments and strings, for the basic safety check (no sorry, no new declarations, no
# metaprogramming).
def proof_code(proof: str) -> str:
    parts, depth, index = [], 0, 0
    while index < len(proof):
        if proof.startswith("/-", index):
            depth += 1
            parts.append(" ")
            index += 2
        elif depth and proof.startswith("-/", index):
            depth -= 1
            index += 2
        elif depth:
            index += 1
        elif proof.startswith("--", index):
            end = proof.find("\n", index)
            index = len(proof) if end == -1 else end
        elif proof[index] == '"':
            index += 1
            while index < len(proof) and proof[index] != '"':
                index += 2 if proof[index] == "\\" else 1
            index += 1
            parts.append(" ")
        else:
            parts.append(proof[index])
            index += 1
    return "".join(parts)


# this is for: checking the proofs of one problem; the other tools and passes compile through it too.
class LeanCompileTool(BaseTool):
    name = "lean_compile"
    description = (
        "Check a by-proof supplied as proof text OR a proof_path in this question's run directory; "
        "the theorem statement stays fixed. Empty proof inputs are treated as omitted. A valid proof is "
        "saved and scored in the same call; a failed check returns brief.errors and brief.goal_at_first_error."
    )
    parameters = {
        "type": "object", "properties": {
            "proof": {"type": "string", "description": "Complete by-proof text; omit when using proof_path."},
            "proof_path": {"type": "string", "description": "File containing only a by-proof, e.g. workspace/candidate_a.lean."},
        },
        # Exactly one input is checked in resolve_proof; Anthropic rejects top-level anyOf/oneOf/allOf.
        "required": [],
        "additionalProperties": False,
    }

    # this is for: the problem, its REPL and the run directory.
    def __init__(self, case, repl, directory=None):
        self.case, self.repl = case, repl
        self.directory = Path(directory).resolve() if directory is not None else None
        self.last_proof = None
        self.checked_generation = -1

    # this is for: the proof to check: given as text, or read from a file in the run directory (a draft or a
    # candidate).
    def resolve_proof(self, proof=None, proof_path=None, *, default_reference=False):
        # Models may fill unused optional string fields with empty placeholders.
        if isinstance(proof, str) and not proof.strip():
            proof = None
        if isinstance(proof_path, str) and not proof_path.strip():
            proof_path = None
        if proof is not None and proof_path is not None:
            raise ValueError("Provide proof or proof_path, not both.")
        if proof_path is not None:
            if self.directory is None:
                raise ValueError("A question run directory is required for proof_path.")
            path = (self.directory / proof_path).resolve()
            if not path.is_relative_to(self.directory):
                raise ValueError("Proof files must be inside this question's run directory.")
            proof = path.read_text(encoding="utf-8")
        if proof is None:
            if not default_reference:
                raise ValueError("Provide proof or proof_path.")
            proof = self.case["reference_proof"]
        return proof.strip()

    # this is for: the full Lean declaration: the statement with the proof under `:=`.
    def declaration(self, proof: str) -> str:
        return (self.case.get("declaration_prefix", "") + self.case["statement"] + " :=\n"
                + "\n".join("  " + line for line in proof.splitlines()))

    # this is for: turning a position in the declaration into a position in the proof (line 1 is `by`).
    def proof_position(self, pos: dict) -> dict:
        offset = len((self.case.get("declaration_prefix", "") + self.case["statement"]).splitlines())
        return {"line": pos["line"] - offset, "column": pos["column"] - 2}

    # this is for: the goal at an error position (the innermost tactic there), so the model can repair it without
    # another call.
    def goal_at(self, proof: str, pos: dict) -> dict | None:
        key = (pos["line"], pos["column"])
        covering = [(index, tactic) for index, tactic in enumerate(self.elaborate(proof).get("tactics", []))
                    if isinstance(tactic.get("pos"), dict) and isinstance(tactic.get("endPos"), dict)
                    and (tactic["pos"]["line"], tactic["pos"]["column"]) <= key
                    <= (tactic["endPos"]["line"], tactic["endPos"]["column"])]
        if not covering:
            return None
        index, tactic = max(covering, key=lambda item: (item[1]["pos"]["line"], item[1]["pos"]["column"]))
        return {"tactic_index": index, "line": self.proof_position(tactic["pos"])["line"],
                "tactic": clip(tactic.get("tactic", ""), 300), "goals": goal_brief(tactic.get("goals", ""), 2000)}

    # this is for: the short failure report: the first errors with their proof lines and the goal at the first one.
    def failure_brief(self, proof: str, errors: list[dict]) -> dict:
        lines = proof.splitlines()
        entries = []
        for error in errors[:3]:
            entry = {"message": clip(error.get("data", ""), 1200)}
            if isinstance(error.get("pos"), dict):
                entry.update(self.proof_position(error["pos"]))
                if 1 <= entry["line"] <= len(lines):
                    entry["source"] = clip(lines[entry["line"] - 1].strip(), 200)
            entries.append(entry)
        brief = {"errors": entries, "error_count": len(errors)}
        first = next((error["pos"] for error in errors if isinstance(error.get("pos"), dict)), None)
        if first is not None:
            try:
                goal = self.goal_at(proof, first)
            except (ReplError, OSError, ValueError, TimeoutError):
                goal = None
            if goal:
                brief["goal_at_first_error"] = goal
        return brief

    # this is for: compiling a proof in the problem's context, after making sure the theorem itself is not already
    # defined there.
    def elaborate(self, proof: str, all_tactics: bool = True) -> dict:
        proof = proof.strip()
        if not re.match(r"^by\b", proof) or FORBIDDEN.search(proof_code(proof)):
            raise ValueError("Only a by-proof; no sorry, extra declarations or metaprogramming")
        env = self.repl.ensure_base()
        if self.checked_generation != self.repl.generation:
            check = self.repl.send({"cmd": f"#check {self.case['name']}", "env": env})
            errors = response_errors(check)
            text = " ".join(str(m.get("data", "")) for m in errors).lower()
            # "invalid field": a term named like a prefix of the target (`def IdealGas` next to `namespace IdealGas`)
            # took the dotted name as field access, which Lean tries only after the full name is no constant.
            if not errors or not any(s in text for s in ("unknown identifier", "unknown constant", "invalid field")):
                found = " ".join(str(m.get("data", "")) for m in check.get("messages", []))
                raise ReplError("Target already exists, or its absence cannot be established; "
                                f"#check {self.case['name']} gave: {clip(found or 'no message', 500)}")
            self.checked_generation = self.repl.generation
        return self.repl.send({"cmd": self.declaration(proof), "env": env, "allTactics": all_tactics})

    # this is for: the tool call: check the proof and return valid or the errors (the proof is remembered for the
    # runner).
    def run(self, proof: str | None = None, proof_path: str | None = None) -> dict:
        self.last_proof = None
        result = {"ok": True, "valid": False}
        try:
            proof = self.resolve_proof(proof, proof_path)
            self.last_proof = proof
            response = self.elaborate(proof, all_tactics=False)
            result["messages"] = response.get("messages", [])
            result["tactics"] = response.get("tactics", [])[-8:]
            if response_errors(response) or response.get("sorries") or type(response.get("env")) is not int:
                result["errors"] = response_errors(response)
                if result["errors"]:
                    result["brief"] = self.failure_brief(proof, result["errors"])
                return result
            audit = self.repl.send({"cmd": f"#print axioms {self.case['name']}", "env": response["env"]})
            text = "\n".join(str(m.get("data", "")) for m in audit.get("messages", []))
            match = re.search(r"depends on axioms:\s*\[([^]]*)\]", text, re.DOTALL)
            axioms = {a.strip() for a in match[1].split(",") if a.strip()} if match else set()
            if (response_errors(audit) or (not match and "does not depend on any axioms" not in text)
                    or not axioms <= {"propext", "Classical.choice", "Quot.sound"}):
                result["error"] = "Axiom audit failed"
                return result
            result.update(valid=True, axioms=sorted(axioms))
            return result
        except (ReplError, OSError, ValueError, TimeoutError) as error:
            return {**result, "ok": False, "valid": False, "error": str(error)}
