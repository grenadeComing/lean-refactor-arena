# File: the read_file tool: read lines of a file in the problem's run directory (drafts, notes, tool outputs,
# candidates).

from pathlib import Path

from .base_tool import BaseTool


# this is for: reading files of one problem's run directory.
class ReadFileTool(BaseTool):
    name = "read_file"
    description = "Read lines from a draft, notes file, or saved tool output in this question's run directory. Returns numbered lines and a continuation line."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path returned by write_file or output_path returned by a Lean tool."},
            "start_line": {"type": "integer", "minimum": 1, "description": "First line, starting at 1; default 1."},
            "end_line": {"type": "integer", "minimum": 1, "description": "Last line inclusive; default start_line + 79. At most 200 lines per call."},
        },
        "required": ["path"], "additionalProperties": False,
    }

    # this is for: the run directory.
    def __init__(self, directory):
        self.directory = Path(directory).resolve()

    # this is for: the tool call: return the requested lines (the file must be inside the run directory).
    def run(self, path: str, start_line: int = 1, end_line: int | None = None):
        target = (self.directory / path).resolve()
        end_line = start_line + 79 if end_line is None else end_line
        if not target.is_relative_to(self.directory):
            return {"ok": False, "error": "Read only files inside this question's run directory."}
        if start_line < 1 or end_line < start_line:
            return {"ok": False, "error": "Use 1 <= start_line <= end_line."}
        try:
            lines = target.read_text().splitlines()
        except (OSError, UnicodeError) as error:
            return {"ok": False, "error": str(error)}
        selected, size = [], 0
        for number in range(start_line, min(end_line, start_line + 199, len(lines)) + 1):
            line = f"{number}: {lines[number - 1]}"
            if size + len(line.encode()) > 16000:
                break
            selected.append(line)
            size += len(line.encode()) + 1
        last = start_line + len(selected) - 1
        if not selected and start_line <= len(lines):
            return {"ok": False, "error": "This line exceeds the 16000-byte read limit.", "line": start_line}
        return {"ok": True, "path": str(target.relative_to(self.directory)),
                "start_line": start_line, "end_line": last, "total_lines": len(lines),
                "next_line": last + 1 if last < len(lines) else None,
                "content": "\n".join(selected)}
