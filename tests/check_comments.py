# File: checks the code-comment rule of this repository: every Python file starts with a "# File:" comment that says
# what it is for, and every function and class has a "# this is for:" comment right above it.
# Usage: python tests/check_comments.py   (prints what is missing; exit code 1 if anything is)

import ast
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


# this is for: the functions and classes of one file that have no "# this is for" comment above them.
def missing_comments(path):
    lines = path.read_text().splitlines()
    missing = []
    for node in ast.walk(ast.parse("\n".join(lines))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            above = first - 2   # walk up over the comment block right above the definition
            while above >= 0 and lines[above].strip().startswith("#") and not lines[above].strip().startswith("# this is for"):
                above -= 1
            if above < 0 or not lines[above].strip().startswith("# this is for"):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}")
    return missing


# this is for: going through every Python file outside tests/ and reporting what is missing.
def main():
    problems = []
    for path in sorted(ROOT.rglob("*.py")):
        if ".git" in path.parts or path.parts[len(ROOT.parts)] == "tests":
            continue
        text = path.read_text()
        if text.strip() and not text.startswith("# File:"):
            problems.append(f"{path.relative_to(ROOT)}: no '# File:' header")
        problems += missing_comments(path)
    print("\n".join(problems) or "every file and function is commented")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
