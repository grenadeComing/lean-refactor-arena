# File: what a tool result looks like for the model. A big result is saved as a text file under tool_outputs/ and the
# model gets a short version with the file's path; check results are cut down to what the model acts on.

import json
from pathlib import Path
import re
import textwrap


# this is for: cutting a long text for the model (the saved file keeps all of it).
def clip(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit] + " …[truncated; see output_path]"


# this is for: showing the targets before the local context, with explicit counts for omitted goals and lines.
# Lean's pretty-printer separates goals with blank lines and marks each target with a leading turnstile.
def goal_brief(goals, limit=800):
    texts = goals if isinstance(goals, list) else [goals]
    blocks = [block for text in texts if text for block in re.split(r"\n\s*\n", str(text).strip()) if block]
    parsed, unparsed = [], []
    for block in blocks:
        marker = re.search(r"(?m)^[ \t]*⊢[ \t]?", block)
        if marker is None:
            if block.strip() != "no goals":
                unparsed.append(block)
            continue
        context = block[:marker.start()].strip().splitlines()
        case = context.pop(0) if context and context[0].startswith("case ") else None
        parsed.append((case, block[marker.end():].strip(), context))
    shown = []
    # At most four goals inline; a large branch split still reports the total, not just its first state.
    budget = max(40, (limit - 100) // max(1, min(4, len(parsed))) - 100)
    for number, (case, target, context) in enumerate(parsed[:4], 1):
        target_view = clip(target, budget)
        remaining, locals_view = max(0, budget - len(target_view)), []
        for line in reversed(context):
            if len(line) + 1 > remaining:
                break
            locals_view.insert(0, line)
            remaining -= len(line) + 1
        item = {"goal": number, "target": "⊢ " + target_view,
                "locals": "\n".join(locals_view), "omitted_context_lines": len(context) - len(locals_view)}
        if case:
            item["case"] = clip(case, 80)
        shown.append(item)
    result = {"goal_count": len(parsed), "goals": shown, "omitted_goals": max(0, len(parsed) - len(shown))}
    if unparsed:
        # Do not claim an opaque REPL message is a parsed goal, or silently discard it.
        result.update(goal_count=None, unparsed=clip("\n\n".join(unparsed), max(40, limit // 4)))
    return result


# this is for: removing errors that also appear in messages (the REPL reports them twice).
def deduplicate(value):
    if isinstance(value, list):
        return [deduplicate(item) for item in value]
    if isinstance(value, dict):
        result = {key: deduplicate(item) for key, item in value.items()}
        if "errors" in result and "messages" in result:
            errors = [error for error in result["errors"] if error not in result["messages"]]
            if errors:
                result["errors"] = errors
            else:
                del result["errors"]
        return result
    return value


# this is for: counting the errors in a result.
def error_count(value):
    if isinstance(value, list):
        return sum(error_count(item) for item in value)
    if isinstance(value, dict):
        return (int(value.get("severity") == "error" or bool(value.get("error")))
                + sum(error_count(item) for item in value.values()))
    return 0


# this is for: turning a result into readable text lines plus an index of its sections (for the saved file).
def readable(value):
    lines, sections = [], []

    # this is for: writing one value (recursively) as indented lines.
    def visit(item, label, depth):
        indent = "  " * depth
        if isinstance(item, (dict, list)) and item:
            lines.append(f"{indent}{label}:")
            entries = item.items() if isinstance(item, dict) else enumerate(item)
            for key, child in entries:
                if depth == 1 and isinstance(item, list) and isinstance(child, dict):
                    section = {"section": f"{label}[{key}]", "line": len(lines) + 1}
                    section.update({k: child[k] for k in ("severity", "pos", "tactic_index", "ok", "goals_closed", "backend_error") if k in child})
                    description = child.get("data", child.get("tactic", ""))
                    if description:
                        section["summary"] = str(description).splitlines()[0][:160]
                    sections.append(section)
                visit(child, str(key), depth + 1)
        else:
            text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            parts = text.splitlines() or [""]
            if len(parts) == 1 and len(text) <= 400:
                lines.append(f"{indent}{label}: {text}")
                return
            lines.append(f"{indent}{label}:")
            for part in parts:
                # Bound physical line length so line-based reads can always advance.
                lines.extend(indent + "  " + chunk for chunk in
                             (textwrap.wrap(part, width=400, replace_whitespace=False,
                                            drop_whitespace=False) or [""]))

    if isinstance(value, dict):
        for key, item in value.items():
            visit(item, key, 1)
    else:
        visit(value, "value", 1)
    return "\n".join(lines) + "\n", sections


# The reply a check tool sends to the model; the log and output_path keep the full result.
CHECK_TOOLS = {"lean_compile", "lean_edit", "lean_try"}
CHECK_FIELDS = ("written", "ok", "error", "hint", "valid", "backend_error_count", "candidate_id", "reused", "score",
                "best_candidate_id", "best_combined_pct", "brief", "similar_names", "best_hotspots", "best_length_regions", "runner_optimized",
                "output_path")
LATER_ERROR_CHARS = 300


# this is for: the short version of a check's errors: the first error whole, later ones clipped (they are usually its
# cascade).
def check_brief(brief):
    view = {}
    for key, value in brief.items():
        if key == "path":
            continue
        if key == "errors" and value:
            value = value[:1] + [{**error, "message": clip(error.get("message", ""), LATER_ERROR_CHARS)}
                                 for error in value[1:]]
        elif key == "applied" and isinstance(value, dict):
            value = check_brief(value)
        view[key] = value
    return view


# this is for: the part of a check result the model sees (no section index, counters or default axioms).
def model_view(name, result):
    if name == "lean_inspect_name":
        return {key: result[key] for key in ("ok", "error", "name", "exists", "brief", "output_path") if key in result}
    if name not in CHECK_TOOLS:
        return result
    view = {}
    for key in CHECK_FIELDS:
        if key not in result:
            continue
        value = result[key]
        if ((key == "ok" and value is True) or (key in ("backend_error_count", "reused") and not value)
                or (key == "best_combined_pct" and value is None)):
            continue
        if key == "score" and isinstance(value, dict):
            value = {k: v for k, v in value.items() if v is not None and k != "evaluation_complete"}
        elif key == "brief" and isinstance(value, dict):
            value = check_brief(value)
        view[key] = value
    return view


# this is for: saving a big result to tool_outputs/<label>.txt and returning a short version that points to it.
def prepare_result(result, directory: Path, label: str, *, title=None, exchanges=None):
    result = deduplicate(result)
    if exchanges is None and len(json.dumps(result, ensure_ascii=False).encode()) <= 12000:
        return result
    lines = [f"# {title or label}", ""]
    sections = []

    # this is for: one section of the saved file.
    def block(heading, value):
        sections.append({"section": heading, "line": len(lines) + 1})
        lines.append(f"## {heading}")
        text, entries = readable(value)
        sections.extend({**entry, "section": f"{heading}/{entry['section']}",
                         "line": entry["line"] + len(lines)} for entry in entries)
        lines.extend(text.splitlines())
        lines.append("")

    block("Tool result", result)
    for index, exchange in enumerate(exchanges or [], 1):
        block(f"REPL exchange {index}", exchange)
    text = "\n".join(lines) + "\n"
    relative = Path("tool_outputs") / f"{label}.txt"
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    summary = {key: (value[:500] if isinstance(value, str) else value)
               for key, value in result.items() if not isinstance(value, (list, dict))}
    if "axioms" in result:
        summary["axioms"] = result["axioms"]
    # Tools put the few lines needed for the next edit in `brief`, saving a read_file request.
    for key in ("brief", "score"):
        if key in result:
            summary[key] = result[key]
    # The document layout and read_file usage are in the system prompt; every reply stays in context.
    summary.update(
        output_path=str(relative), total_lines=len(text.splitlines()),
        headline=title or label, error_count=error_count(result),
        sections=sections[:4 if "brief" in result else 16], section_count=len(sections),
    )
    return summary
