# File: where a proof spends its heartbeats, from ONE compile with Lean's own trace profiler (trace.profiler +
# trace.profiler.useHeartbeats, see trace_profile.lean). Every tactic run is a trace node (class Elab.step) with its
# inclusive heartbeats, blocks included (e.g. the search of a `grind => ...` block); nodes are mapped to the REPL's
# tactic spans (allTactics of the same compile) by their pretty-printed text, inside the parent node's span. Used
# for the hotspots shown to the model; the heartbeat pass keeps profile.py (it needs the saved goal states).

from pathlib import Path
import re
import time

from .repl import ReplError, response_errors
from .scoring import without_comments

HELPER = Path(__file__).with_name("trace_profile.lean").read_text()
HEADER = re.compile(r"^AGENT_TRACE_PROFILE (\d+)$", re.MULTILINE)
EMOJI = re.compile(r"^(?:✅|❌|\U0001f4a5)️?\s*")


# this is for: comparing the profiler's pretty-printed tactic with the REPL's (both from Lean's formatter). Comments
# go: the REPL's text keeps the comment after a tactic's last token, the trace's text does not.
def norm(text):
    return re.sub(r"\s+", "", without_comments(text))


# this is for: whether one source span lies inside another (keys are (line, column, end_line, end_column)).
def inside(inner, outer):
    return outer[:2] <= inner[:2] and inner[2:] <= outer[2:]


# this is for: the trace lines of the helper as a tree (depth-indented lines, children in execution order).
def parse_tree(lines):
    root = {"cls": "root", "hb": 0.0, "text": "", "tag": "", "nodes": 0, "children": []}
    stack = [(-1, root)]
    for line in lines:
        parts = line.split("\t", 5)
        if len(parts) < 6:
            continue
        depth, cls, raw, tag, nodes, text = int(parts[0]), parts[1], float(parts[2]), parts[3], int(parts[4]), parts[5]
        node = {"cls": cls, "hb": raw / 1000, "tag": tag, "nodes": nodes,
                "text": EMOJI.sub("", text.replace("␤", "\n")), "children": []}
        while stack[-1][0] >= depth:
            stack.pop()
        stack[-1][1]["children"].append(node)
        stack.append((depth, node))
    # Wrapper commands (`set_option ... in`, `open ... in`, Mathlib's `lemma` macro) span the whole compile but come
    # out as separate, childless nodes: each elabCommand turns its own traces into messages before the wrapper's node
    # is closed. They would count everything twice; childless top-level nodes go (the rest is in the helper total).
    root["children"] = [c for c in root["children"] if c["children"]]
    root["hb"] = sum(child["hb"] for child in root["children"])
    root["nodes"] = sum(child["nodes"] for child in root["children"])
    return root


# this is for: profiling proofs of one problem with the trace profiler.
class TraceProfiler:

    # this is for: setting up the profiler with the problem's compile tool.
    def __init__(self, compiler):
        self.compiler = compiler
        self.env, self.generation = None, -1
        self.seconds_per_heartbeat = None   # of the last profile, to tell whether the next one fits a time budget

    # this is for: a REPL environment with the helper loaded (loaded again after a REPL restart).
    def environment(self):
        repl = self.compiler.repl
        repl.ensure_base()
        if self.generation != repl.generation:
            loaded = repl.load_helper(HELPER)
            if response_errors(loaded):
                raise ReplError(f"Cannot load trace profiling helper: {response_errors(loaded)}")
            self.env, self.generation = loaded["env"], repl.generation
        return self.env

    # this is for: one profiled compile: the REPL reply (trace text and allTactics) and its seconds (not counting a
    # REPL restart or the helper's loading).
    def compile(self, proof):
        case = self.compiler.case
        # Like CandidateScorer.measure: comments out of the prefix (a /-! doc is its own command); lines are kept.
        declaration = (without_comments(case.get("declaration_prefix", "")) + case["statement"] + " :=\n"
                       + "\n".join("  " + line for line in proof.splitlines()))
        env = self.environment()
        started = time.monotonic()
        response = self.compiler.repl.send({"cmd": "#agent_trace_profile 0 in\n" + declaration, "env": env,
                                            "allTactics": True})
        return response, time.monotonic() - started

    # this is for: the proof's tactic spans with inclusive and own heartbeats (own = not in a span inside it), plus
    # the heartbeats outside tactics (header, kernel check). Tracing itself allocates, so a profiled compile counts
    # more heartbeats than a plain one (1.15-1.7x). With the plain total (`measured`, the candidate's scored
    # heartbeats), the overhead is removed per trace node: c = (profiled - measured) / trace nodes, and every count
    # loses c per trace node under it.
    def profile(self, proof, measured=None):
        response, seconds = self.compile(proof)
        if response_errors(response) or response.get("sorries"):
            raise ValueError("The proof must check before it can be profiled.")
        text = "\n".join(str(m.get("data", "")) for m in response.get("messages", []))
        found = HEADER.search(text)
        if found is None:
            raise ValueError("No trace profile in the REPL reply.")
        tree = parse_tree(text[found.end():].lstrip("\n").splitlines())

        # The REPL lists one entry per tactic run (a tactic under `<;>` once per goal) in execution order, the same
        # order as the trace's tactic nodes. So each node takes the first unused entry with its text that lies inside
        # the parent node's span. Source order is not execution order: `cases x with (pre) | a => ..` runs `pre`
        # before every alternative, and identical tactics in several alternatives must stay apart.
        spans, queues = {}, {}
        for tactic in response.get("tactics", []):
            if not isinstance(tactic.get("pos"), dict) or not isinstance(tactic.get("endPos"), dict):
                continue
            # The helper's first line shifts the declaration down by one line.
            pos = self.compiler.proof_position({"line": tactic["pos"]["line"] - 1, "column": tactic["pos"]["column"]})
            end = self.compiler.proof_position({"line": tactic["endPos"]["line"] - 1,
                                                "column": tactic["endPos"]["column"]})
            key = (pos["line"], pos["column"], end["line"], end["column"])
            span = spans.setdefault(key, {"key": key, "line": pos["line"], "end_line": end["line"],
                                          "tactic": tactic.get("tactic", ""), "norm": norm(tactic.get("tactic", "")),
                                          "inclusive": 0.0, "inner": 0.0, "nodes": 0, "inner_nodes": 0, "runs": 0})
            queues.setdefault(span["norm"], []).append(span)
        first, totals = {}, {"tactics": 0.0, "tactic_nodes": 0}

        # this is for: assigning each tactic node to the first unused REPL entry with its text inside its parent's
        # span (a node with no such entry, e.g. a failed attempt under `first`, stays part of its parent).
        def visit(node, current):
            target = current
            if node["cls"] == "Elab.step":
                text = norm(node["text"])
                queue = queues.get(text, [])
                if current is None or current["norm"] != text:  # same syntax one level down: already counted
                    for index in range(first.get(text, 0), len(queue)):
                        if queue[index] is not None and (current is None or inside(queue[index]["key"], current["key"])):
                            target, queue[index] = queue[index], None  # each entry is one run
                            break
                    while first.get(text, 0) < len(queue) and queue[first.get(text, 0)] is None:
                        first[text] = first.get(text, 0) + 1
                if target is not current:
                    target["inclusive"] += node["hb"]
                    target["nodes"] += node["nodes"]
                    target["runs"] += 1
                    if current is None:
                        totals["tactics"] += node["hb"]
                        totals["tactic_nodes"] += node["nodes"]
                    else:
                        current["inner"] += node["hb"]
                        current["inner_nodes"] += node["nodes"]
            for child in node["children"]:
                visit(child, target)

        visit(tree, None)
        total = int(found[1])  # the same compile's total, measured like metrics.lean
        per_node = max(0.0, (total - measured) / tree["nodes"]) if measured and tree["nodes"] else 0.0

        # this is for: a count with the tracing overhead of its trace nodes removed.
        def corrected(hb, nodes):
            return round(max(0.0, hb - per_node * nodes))
        result = [{"line": s["line"], "column": s["key"][1],
                   "end_line": s["end_line"], "end_column": s["key"][3],
                   "tactic": s["tactic"], "runs": s["runs"],
                   "inclusive": corrected(s["inclusive"], s["nodes"]),
                   "own": corrected(s["inclusive"] - s["inner"], s["nodes"] - s["inner_nodes"])}
                  for s in sorted(spans.values(), key=lambda s: s["key"])]
        if measured:
            self.seconds_per_heartbeat = seconds / measured
        return {"total": measured or total, "profiled_total": total, "spans": result,
                "outside_tactics": corrected(total - totals["tactics"], tree["nodes"] - totals["tactic_nodes"])}
