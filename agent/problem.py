# File: one problem as the agent needs it: the statement, the reference proof, and the Lean text before the theorem
# (its context), read from the project file in the problem's environment.

import re


# this is for: splitting the text before the theorem into the context and the lines attached to the theorem (doc
# comment, attributes, `open ... in`), which must stay with the declaration.
def split_declaration_prefix(context):
    boundary = len(context)
    while True:
        text = context[:boundary].rstrip()
        if text.endswith("-/"):
            depth = 0
            for token in reversed(list(re.finditer(r"/-|-/", text))):
                depth += 1 if token[0] == "-/" else -1
                if depth == 0:
                    boundary = token.start()
                    break
            else:
                break
            continue
        wrappers = list(re.finditer(
            r"(?m)^[ \t]*(?:(?:set_option|omit|include|open|variable)[^\n]*\bin|@\[[^]]*\]|private|protected|noncomputable|public)[ \t]*$",
            text,
        ))
        wrapper = wrappers[-1] if wrappers else None
        if wrapper and wrapper.end() == len(text):
            boundary = wrapper.start()
            continue
        break
    return context[:boundary], context[boundary:]


# this is for: building the problem record: the reference proof from src, the context from the project file (located
# by its line numbers, or by an exact unique match when the lines moved).
def load_case(row, root):
    case = dict(row)
    if not isinstance(case.get("name"), str) or not re.fullmatch(r"[\w'.]+", case["name"]):
        raise ValueError("Provide a fully-qualified Lean theorem name")
    case["statement"] = case["statement"].strip()
    if "reference_proof" not in case:
        src = case["src"].strip()
        if not src.startswith(case["statement"]):
            raise ValueError("src must start with the exact statement")
        suffix = src[len(case["statement"]):].lstrip()
        if not suffix.startswith(":="):
            raise ValueError("Missing proof after statement")
        case["reference_proof"] = suffix[2:].strip()
    if "context" not in case and case.get("file_path"):
        path = (root / case["file_path"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Source file must be inside project-root")
        lines = path.read_text().splitlines(keepends=True)
        start, end = case["start_line"], case["end_line"]
        if not 1 <= start <= end <= len(lines) or "".join(lines[start-1:end]).strip() != case["src"].strip():
            # Recorded line numbers may belong to a different supported revision.
            # Relocate only an exact, unique source match; never guess a theorem boundary.
            source, snippet = "".join(lines), case["src"].strip()
            if source.count(snippet) != 1:
                raise ValueError("Source differs from benchmark; check project version")
            offset = source.index(snippet)
            start = source[:offset].count("\n") + 1
            end = start + len(snippet.splitlines()) - 1
            case.update(start_line=start, end_line=end)
        case["context"], case["declaration_prefix"] = split_declaration_prefix("".join(lines[:start-1]))
    if "context" not in case:
        case["context"] = case["header"]
    return case


# this is for: the text submitted for a problem, in the reference layout: the statement, ` := ` and the proof's first
# line on the same line, later lines indented under it, no trailing newline (a line break right after `:=` costs one
# token in the official count). The reference proof itself is submitted as the benchmark's own declaration.
def final_declaration(case, proof):
    if case.get("src") and proof.strip() == case["reference_proof"].strip():
        return case["src"].strip()
    first, *rest = proof.strip().splitlines()
    return case["statement"].strip() + " := " + first + "".join("\n  " + line for line in rest)
