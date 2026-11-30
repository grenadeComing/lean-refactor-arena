# File: the search_project tool: text search over the declarations in the problem's own project files and its
# dependencies (e.g. Mathlib), with a #check of whether each name is usable in the problem's context.

from pathlib import Path
import re

from .base_tool import BaseTool
from ..lean.repl import ReplError, response_errors


KINDS = r"theorem|lemma|def|abbrev|instance|structure|class|inductive|opaque|axiom"
DECLARATION = re.compile(
    r"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable|partial|unsafe|nonrec|scoped)\s+)*"
    rf"({KINDS})\s+([^\s:(\[{{]+)")
SCOPE_OPEN = re.compile(r"^\s*(?:(?:noncomputable|public)\s+)?(namespace|section|mutual)\b\s*([^\s-]*)")
SCOPE_END = re.compile(r"^\s*end\b")


# this is for: the .lean files of the project, or of its Lake dependencies.
def lean_files(root: Path, scope: str):
    if scope in ("project", "all"):
        yield from (path for path in root.rglob("*.lean") if ".lake" not in path.relative_to(root).parts)
    packages = root / ".lake" / "packages"
    if scope in ("dependencies", "all") and packages.is_dir():
        yield from packages.rglob("*.lean")


# this is for: the declarations of one file with namespace-qualified names (a line scan, not a Lean parser).
def declarations(path: Path, root: Path, origin: str):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return
    stack, depth = [], 0
    for number, line in enumerate(lines, 1):
        if depth or "/-" in line:
            # Skip block comments and docstrings, including nested ones.
            depth += line.count("/-") - line.count("-/")
            depth = max(depth, 0)
            if depth or line.lstrip().startswith(("/-", "-/")):
                continue
        opened = SCOPE_OPEN.match(line)
        if opened:
            stack.append(opened[2] if opened[1] == "namespace" else None)
            continue
        if SCOPE_END.match(line):
            if stack:
                stack.pop()
            continue
        found = DECLARATION.match(line)
        if not found:
            continue
        kind, name = found[1], found[2]
        if name.startswith("_root_."):
            full = name[len("_root_."):]
        else:
            prefix = ".".join(part for part in stack if part)
            full = f"{prefix}.{name}" if prefix else name
        statement = " ".join(part.strip() for part in lines[number - 1:number + 2])
        yield {"name": full, "kind": kind, "file": str(path.relative_to(root)), "line": number,
               "origin": origin, "private": bool(re.match(r"^\s*(?:@\[[^\]]*\]\s*)*private\b", line)),
               "statement": statement.split(":=")[0]}


# this is for: searching declarations for one problem (the file index is built once).
class SearchProjectTool(BaseTool):
    name = "search_project"
    description = (
        "Search declarations in this question's pinned project sources (and optionally its Lake dependencies, "
        "e.g. Mathlib) by a case-insensitive name or statement fragment. Returns namespace-qualified names, "
        "file:line and the checked type of names usable in this question's Lean context. "
        "A multi-word query that matches nothing as a whole matches declarations containing all its words; an empty "
        "project search continues in the dependencies. Check at most 25 matching declarations before returning "
        "5 usable results by default (at most 10); unexamined_count reports the remaining matches."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Fragment of a name or statement, e.g. InitStates or card_le."},
            "scope": {"type": "string", "enum": ["project", "dependencies", "all"],
                      "description": "project (default), dependencies (Lake packages), or all."},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    # this is for: the compile tool (its REPL gives the project root and runs the usability checks).
    def __init__(self, compiler, root=None):
        self.compiler = compiler
        self.root = Path(root) if root is not None else None
        self.index = {}
        self.checked_names = {}

    # this is for: the project directory that is searched.
    def project_root(self):
        return (self.root or self.compiler.repl.project_root).resolve()

    # this is for: the declaration index of a scope (project, dependencies or all), built on first use.
    def entries(self, scope):
        if scope not in self.index:
            root = self.project_root()
            found = []
            for part in ("project", "dependencies") if scope == "all" else (scope,):
                if part in self.index:
                    found += self.index[part]
                    continue
                part_entries = [entry for path in lean_files(root, part)
                                for entry in declarations(path, root, part)]
                self.index[part] = part_entries
                found += part_entries
            self.index[scope] = found
        return self.index[scope]

    # this is for: the usable name's checked type, or None for an unavailable name, cached in this immutable
    # problem context. REPL failures propagate to the call and are never cached as unavailable names.
    def available(self, name):
        if name not in self.checked_names:
            env = self.compiler.repl.ensure_base()
            response = self.compiler.repl.send({"cmd": f"#check @{name}", "env": env})
            if response_errors(response):
                self.checked_names[name] = None
            else:
                checked = next((str(m.get("data", "")).strip() for m in response.get("messages", [])
                                if m.get("severity") == "info" and str(m.get("data", "")).strip()), None)
                if not checked:
                    raise ReplError(f"No #check type was returned for {name}")
                self.checked_names[name] = checked
        return self.checked_names[name]

    # this is for: the tool call: find matching declarations (the whole query, then all its words, then the
    # dependencies), best name matches first, at most 10.
    def run(self, query: str, scope: str = "project", max_results: int | None = None) -> dict:
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 200:
            return {"ok": False, "error": "query must contain 2-200 characters"}
        if scope not in ("project", "dependencies", "all"):
            return {"ok": False, "error": "scope must be project, dependencies or all"}
        limit = 10
        if max_results is None:
            max_results = 5
        if type(max_results) is not int:
            return {"ok": False, "error": f"max_results must be an integer from 1 to {limit}"}
        max_results = min(max(max_results, 1), limit)  # out of range: clamp rather than spend a reply on an error
        needle = query.strip().lower()
        target = self.compiler.case["name"]

        # this is for: the matching declarations in one scope.
        def find(scope, words=None):
            # this is for: whether a text matches the query (or contains all its words).
            def hit(text):
                return all(word in text for word in words) if words else needle in text
            return [entry for entry in self.entries(scope)
                    if entry["name"] != target and not entry["name"].endswith("." + target)
                    and (hit(entry["name"].lower()) or hit(entry["statement"].lower()))]
        matches, searched = find(scope), scope
        if not matches and len(needle.split()) > 1:
            matches = find(scope, needle.split())
        if not matches and scope == "project":
            matches, searched = find("dependencies"), "dependencies (nothing in the project)"
            if not matches and len(needle.split()) > 1:
                matches = find("dependencies", needle.split())
        # Name hits before statement hits, exact short names first, then project before dependencies.
        # this is for: the order of results: name hits, exact names, project before dependencies, shorter names.
        def rank(entry):
            short = entry["name"].rsplit(".", 1)[-1].lower()
            return (needle not in entry["name"].lower(), short != needle, entry["origin"] != "project",
                    len(entry["name"]), entry["name"])
        matches.sort(key=rank)
        results, examined, unavailable = [], 0, 0
        error = None
        for entry in matches[:25]:
            try:
                # Same-file private names can resolve here; let Lean decide, just as for public names.
                checked = self.available(entry["name"])
            except (ReplError, OSError, TimeoutError) as failure:
                error = str(failure)
                break
            examined += 1
            if checked is None:
                unavailable += 1
                continue
            # Share a fixed signature budget across the requested results. The source snippet is only an index
            # for matching, never returned as if it were the verified type.
            budget = 4000 // max_results
            statement = checked if len(checked) <= budget else checked[:budget] + " …[type truncated; use lean_inspect_name]"
            results.append({"name": entry["name"], "kind": entry["kind"], "file": f"{entry['file']}:{entry['line']}",
                            "statement": statement, "usable_here": True, "type_truncated": len(checked) > budget})
            if len(results) == max_results:
                break
        result = {"ok": error is None, "query": query, "scope": searched, "match_count": len(matches),
                  "examined_count": examined, "unavailable_count": unavailable, "usable_count": len(results),
                  "unexamined_count": len(matches) - examined, "results": results}
        if error is not None:
            result["error"] = error
        return result
