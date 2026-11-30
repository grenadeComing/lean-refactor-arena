# File: the lean_inspect_name tool: does a name exist in the problem's context, and what is its type (#check,
# optionally #print).

from .base_tool import BaseTool
from ..lean.repl import PersistentLeanRepl, ReplError, response_errors
from ..tool_output import clip

# #check fits in 1000 characters for ~97% of names seen; #print keeps its first 1500 inline.
TYPE_CHARS, DEFINITION_CHARS, ERROR_CHARS = 1000, 1500, 400


# this is for: the #check (and #print) output, returned inline.
def name_brief(messages, errors, include_print):
    infos = [m for m in messages if m.get("severity") == "info" and str(m.get("data", "")).strip()]
    by_line = {}
    for message in infos:
        by_line.setdefault((message.get("pos") or {}).get("line"), str(message["data"]).strip())
    checked = by_line.get(1, str(infos[0]["data"]).strip() if infos else None)
    printed = by_line.get(2, str(infos[1]["data"]).strip() if len(infos) > 1 else None)
    brief = {}
    if checked:
        brief["type"] = clip(checked, TYPE_CHARS)
    if include_print and printed:
        brief["definition"] = clip(printed, DEFINITION_CHARS)
    if errors:
        brief["error"] = clip(errors[0].get("data", ""), ERROR_CHARS)
    return brief


# this is for: looking up names in one problem's context.
class LeanInspectNameTool(BaseTool):
    name = "lean_inspect_name"
    description = ("Check a Lean identifier's type in the original project context; optionally print its definition. "
                   "brief.type holds the #check output and brief.definition the start of #print.")
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Lean identifier, e.g. Finset.card_bij'."},
            "include_print": {"type": "boolean", "description": "Also run #print; defaults to false."},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    # this is for: the problem's REPL.
    def __init__(self, repl: PersistentLeanRepl):
        self.repl = repl

    # this is for: the tool call: #check (and #print) the name.
    def run(self, name: str, include_print: bool = False) -> dict:
        name = name.strip()
        if not name or "\n" in name or "\r" in name:
            return {"ok": False, "error": "Provide a single Lean identifier."}
        try:
            env = self.repl.ensure_base()
            command = f"#check {name}"
            if include_print:
                command += f"\n#print {name}"
            response = self.repl.send({"cmd": command, "env": env})
            messages = response.get("messages", [])
            errors = response_errors(response)
            return {
                "ok": True,
                "name": name,
                "exists": not errors and any(m.get("severity") == "info" for m in messages),
                "messages": messages,
                "errors": errors,
                "brief": name_brief(messages, errors, include_print),
            }
        except (ReplError, OSError, ValueError, TimeoutError) as error:
            return {"ok": False, "error": str(error)}
