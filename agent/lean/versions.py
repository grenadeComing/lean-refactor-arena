# File: the zero-shot check: does the unchanged proof compile in another Lean version of the problem's project? The
# file's text before the theorem plus the theorem with the proof is written to a temporary file and compiled
# with `lake env lean` in that version's checkout.

import json
from pathlib import Path
import re
import subprocess

from ..problem import split_declaration_prefix
from .repl import bounded_timeout
from preparation.environments import git_revision


# this is for: the text before the theorem in another version's copy of the file (found by the unchanged statement).
def version_context(case, root):
    # Never transfer the source revision's preceding declarations to another revision.
    if not case.get("file_path"):
        return case.get("header") or case.get("context", ""), case.get("declaration_prefix", "")
    source = (root / case["file_path"]).read_text()
    statement = case["statement"].strip()
    if source.count(statement) != 1:
        raise ValueError("Cannot uniquely locate the unchanged statement in this version's source")
    return split_declaration_prefix(source[:source.index(statement)])


# this is for: the file text without comments, to detect a `module` header line.
def without_comments_prefix(text):
    return re.sub(r"--[^\n]*", "", re.sub(r"/-.*?-/", "", text, flags=re.DOTALL))


# this is for: compiling the proof in one other Lean version: first the context alone (a context failure is not the
# proof's fault), then with the proof; it passes with no errors and only the standard axioms.
def check_version(case, proof, version, revision, root, directory, timeout=300, deadline=None):
    result = {"version": version, "revision": revision, "status": "unavailable", "passed": None}
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"Version environment missing: {root}")
        if (root / "lean-toolchain").read_text().strip() != f"leanprover/lean4:{version}" or git_revision(root) != revision:
            raise ValueError(f"Version/revision mismatch: {root}")
        context, prefix = version_context(case, root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{version}.lean"
        # Establish the context separately: missing imports/build artifacts are not proof failures.
        path.write_text(context + "\n")
        command = ["lake", "env", "lean", "--json", str(path.resolve())]
        context_run = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=bounded_timeout(timeout, deadline))
        if context_run.returncode:
            result.update(error="Version context failed to compile", stdout=context_run.stdout, stderr=context_run.stderr)
            return result
        declaration = prefix + case["statement"] + " :=\n" + "\n".join("  " + line for line in proof.splitlines())
        # Lean's module system rejects `#print axioms` inside a `module` file; there the check is a clean compile
        # without sorry (the axioms were already audited in the question's main version).
        is_module = re.search(r"^\s*module\s*$", without_comments_prefix(context), re.MULTILINE) is not None
        path.write_text(context + "\n" + declaration + ("\n" if is_module else f"\n#print axioms {case['name']}\n"))
        run = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=bounded_timeout(timeout, deadline))
        messages = []
        for line in run.stdout.splitlines():
            try:
                messages.append(json.loads(line))
            except ValueError:
                continue
        text = "\n".join(str(m.get("data", "")) for m in messages)
        match = re.search(r"depends on axioms:\s*\[([^]]*)\]", text, re.DOTALL)
        axioms = {a.strip() for a in match[1].split(",") if a.strip()} if match else set()
        if is_module:
            audited = "declaration uses 'sorry'" not in text
        else:
            audited = (match is not None or "does not depend on any axioms" in text) and axioms <= {"propext", "Quot.sound", "Classical.choice"}
        passed = run.returncode == 0 and audited and not any(m.get("severity") == "error" for m in messages)
        result.update(status="passed" if passed else "failed", passed=bool(passed),
                      stdout=run.stdout, stderr=run.stderr, source_path=str(path))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result["error"] = str(error)
    return result
