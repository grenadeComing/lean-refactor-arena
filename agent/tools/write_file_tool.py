# File: the write_file tool: create or replace a draft or the notes under workspace/. The runner checks a written
# .lean draft at once.

from pathlib import Path

from .base_tool import BaseTool


# this is for: writing the drafts and notes of one problem.
class WriteFileTool(BaseTool):
    name = "write_file"
    # The runner checks every written .lean draft at once (agent/runner.py), so the description says so.
    description = ("Create or replace a UTF-8 draft or notes file under workspace/ in this question's run directory. "
                   "Writing a .lean draft also checks it like lean_compile and returns the check.")
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path such as workspace/candidate_a.lean or workspace/notes.md."},
            "content": {"type": "string", "description": "Complete new file contents; replaces existing contents. Lean drafts contain only a by-proof."},
        },
        "required": ["path", "content"], "additionalProperties": False,
    }

    # this is for: the run directory.
    def __init__(self, directory):
        self.directory = Path(directory).resolve()

    # this is for: the tool call: write the file (only under workspace/).
    def run(self, path: str, content: str):
        target = (self.directory / path).resolve()
        workspace = self.directory / "workspace"
        if target == workspace or not target.is_relative_to(workspace):
            return {"ok": False, "error": "Write drafts and notes under workspace/ in this question's run directory."}
        try:
            replaced = target.exists()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except (OSError, UnicodeError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "path": str(target.relative_to(self.directory)),
                "bytes": len(content.encode("utf-8")), "lines": len(content.splitlines()),
                "replaced": replaced}
