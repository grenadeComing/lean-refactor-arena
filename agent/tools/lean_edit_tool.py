# File: the lean_edit tool: replace lines of a draft (or of a saved candidate) and check the result in the same call.
# The edited lines come back numbered with one line of context, so the next edit needs no read.

import re
import textwrap
from pathlib import Path

from .base_tool import BaseTool
from .lean_compile_tool import LeanCompileTool


# this is for: making sure a draft path is inside workspace/ (edits never touch candidates or tool outputs).
def workspace_draft(directory: Path, path: str) -> Path:
    target = (directory / path).resolve()
    workspace = directory / "workspace"
    if target == workspace or not target.is_relative_to(workspace) or target.suffix != ".lean":
        raise ValueError("Write a .lean draft under workspace/.")
    return target


# this is for: applying line replacements (several at once, non-overlapping) and reporting where each landed.
def apply_edits(proof: str, edits: list[dict]) -> tuple[str, list[dict]]:
    lines = proof.splitlines()
    ranges = []
    for edit in edits:
        start, end, text = edit.get("start_line"), edit.get("end_line"), edit.get("replacement")
        if type(start) is not int or type(end) is not int or not isinstance(text, str):
            raise ValueError("Each edit needs integer start_line/end_line and a replacement string.")
        if not 1 <= start <= end <= len(lines):
            raise ValueError(f"Edit lines {start}-{end} are outside the proof (1-{len(lines)}).")
        ranges.append((start, end, text))
    ranges.sort()
    for (_, end, _), (start, _, _) in zip(ranges, ranges[1:]):
        if start <= end:
            raise ValueError("Edits overlap; combine them or use separate calls.")
    edited, placed, shift = list(lines), [], 0
    for start, end, text in ranges:
        # Written relative to start_line: dedent, then reuse that line's indentation.
        indent = re.match(r"\s*", lines[start - 1])[0]
        new = [indent + line if line.strip() else "" for line in textwrap.dedent(text).splitlines()]
        position = start - 1 + shift
        edited[position:position + end - start + 1] = new
        placed.append({"old_lines": [start, end],
                       "new_lines": [start + shift, start + shift + len(new) - 1] if new else None})
        shift += len(new) - (end - start + 1)
    return "\n".join(edited).strip(), placed


# this is for: editing and checking the drafts of one problem.
class LeanEditTool(BaseTool):
    name = "lean_edit"
    description = (
        "Apply line replacements to a proof draft under workspace/, save it, and check it as lean_compile does, "
        "in one call. Line numbers follow lean_inspect on the base proof (line 1 is by). Several non-overlapping "
        "edits are applied together. A valid proof is saved as a candidate and scored automatically."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Draft to write, e.g. workspace/main.lean."},
            "base": {"type": "string", "description": "Optional saved candidate ID (e.g. candidate7) or run-directory "
                                                      "proof path to edit instead of the current draft at path."},
            "edits": {
                "type": "array", "minItems": 1, "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1,
                                     "description": "Inclusive; equal to start_line for one line."},
                        "replacement": {"type": "string",
                                        "description": "New text for these lines; empty deletes them. Indentation is "
                                                       "relative to start_line's indentation; keep nested lines indented."},
                    },
                    "required": ["start_line", "end_line", "replacement"], "additionalProperties": False,
                },
            },
        },
        "required": ["path", "edits"], "additionalProperties": False,
    }

    # Each edit's new lines plus this many lines around them are shown back, numbered as proof lines, so the next
    # edit needs no read of the draft.
    CONTEXT_LINES = 1

    # this is for: the compile tool, the run directory and the candidate store.
    def __init__(self, compiler: LeanCompileTool, directory, candidates):
        self.compiler, self.candidates = compiler, candidates
        self.directory = Path(directory).resolve()

    # this is for: the tool call: load the base proof, apply the edits, save the draft and check it.
    def run(self, path: str, edits: list[dict], base: str | None = None) -> dict:
        # The runner records compiler.last_proof; a rejected edit must not resave an older proof.
        self.compiler.last_proof = None
        try:
            target = workspace_draft(self.directory, path)
        except ValueError as error:
            return {"ok": False, "valid": False, "error": str(error)}
        try:
            if isinstance(base, str) and base.strip():
                base = base.strip()
                source = (self.candidates.proof(base) if re.fullmatch(r"candidate\d+", base)
                          else self.compiler.resolve_proof(proof_path=base))
            elif target.exists():
                base, source = str(target.relative_to(self.directory)), self.compiler.resolve_proof(proof_path=path)
            else:
                return {"ok": False, "valid": False,
                        "error": f"{path} does not exist; pass base (e.g. a candidate ID) to start from a saved proof."}
            if not isinstance(edits, list) or not edits:
                raise ValueError("Provide at least one edit.")
            proof, placed = apply_edits(source.strip(), edits)
            if proof == source.strip():
                return {"ok": False, "valid": False, "error": "The edits do not change the proof."}
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(proof + "\n", encoding="utf-8")
        except (OSError, UnicodeError, ValueError) as error:
            return {"ok": False, "valid": False, "error": str(error)}
        result = self.compiler.run(proof=proof)
        lines = proof.splitlines()
        for entry in placed:
            if entry["new_lines"]:
                first = max(1, entry["new_lines"][0] - self.CONTEXT_LINES)
                last = min(len(lines), entry["new_lines"][1] + self.CONTEXT_LINES)
                entry["now"] = "\n".join(f"{n}| {lines[n - 1]}" for n in range(first, last + 1))
        edit_brief = {"path": str(target.relative_to(self.directory)), "base": base,
                      "line_count": len(proof.splitlines()), "edits": placed}
        result["brief"] = {**edit_brief, **result.get("brief", {})}
        return result
