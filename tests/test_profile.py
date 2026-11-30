# File: tests of the hotspots shown to the model (agent/lean/trace_profile.py, agent/passes.py main_hotspots) with a
# fixed trace-profile reply instead of Lean: spans matched by text, a block's own heartbeats, the tracing overhead
# removed per trace node, shares of the measured total, and skipping a profile that would not fit its time; and where
# the helpers' `import Lean` goes (after `module` in a module-system file).
# Run: python -m unittest discover tests

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
import shutil


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.lean.repl import PersistentLeanRepl
from agent.lean.trace_profile import TraceProfiler  # noqa: E402
from agent.passes import main_hotspots, length_regions  # noqa: E402
from agent.tools import LeanCompileTool  # noqa: E402

CASE = {"name": "t", "statement": "theorem t : True", "context": "", "reference_proof": "by\n  trivial"}
PROOF = "by\n  simp\n  grind =>\n    finish\n  have h : P := by\n    lia"
# The REPL's tactic spans of the profiled compile (line 1 is the helper's, line 2 the statement, the proof from 3).
TACTICS = [("simp", 4, 4, 4, 8), ("grind =>\n    finish", 5, 4, 6, 12), ("finish", 6, 6, 6, 12),
           ("have h : P := by\n    lia", 7, 4, 8, 9), ("lia", 8, 6, 8, 9)]
# The helper's trace lines: depth, class, raw heartbeats, tag, trace nodes below, text (␤ = newline). The childless
# top-level wrapper node is dropped; the `by` block matches no span. 1600 profiled against 1500 measured: 1 per node.
TRACE = ["0\tElab.command\t1500000\t\t1\t",
         "0\tElab.command\t1500000\t\t100\t",
         "1\tElab.step\t1400000\tby\t90\tby␤  simp␤  grind =>␤    finish␤  have h : P := by␤    lia",
         "2\tElab.step\t100000\tsimp\t5\tsimp",
         "2\tElab.step\t900000\tgrind\t50\tgrind =>␤  finish",
         "3\tElab.step\t600000\tfinish\t30\tfinish",
         "2\tElab.step\t305000\thave\t10\thave h : P := by␤  lia",
         "3\tElab.step\t300000\tlia\t8\tlia"]


# this is for: a REPL that answers the profiled compile with a fixed reply (by default the one above).
class FixedRepl:
    # this is for: a running REPL with nothing sent yet.
    def __init__(self, tactics=TACTICS, trace=TRACE, total=1600):
        self.generation, self.sent = 1, []
        self.tactics, self.trace, self.total = tactics, trace, total

    # this is for: the context environment (always loaded).
    def ensure_base(self):
        return 0

    # this is for: loading the helper (always succeeds).
    def load_helper(self, helper):
        return {"env": 1}

    # this is for: the reply to the profiled compile.
    def send(self, payload, timeout=None):
        self.sent.append(payload)
        tactics = [{"tactic": t, "pos": {"line": a, "column": b}, "endPos": {"line": c, "column": d}}
                   for t, a, b, c, d in self.tactics]
        return {"env": 2, "messages": [{"severity": "info",
                                        "data": f"AGENT_TRACE_PROFILE {self.total}\n" + "\n".join(self.trace)}],
                "tactics": tactics}


# this is for: a candidate store holding only the best candidate, with its measured heartbeats.
class Store:
    # this is for: the one candidate.
    def __init__(self):
        self.entries = [{"candidate_id": "candidate3", "metrics": {"heartbeats": 1500}}]

    # this is for: the ranking main_hotspots reads (the one candidate).
    def ranking(self):
        return self.entries, "combined"

    # this is for: the proof text.
    def proof(self, candidate_id):
        return PROOF


class TraceProfileTest(unittest.TestCase):
    # this is for: own heartbeats per span with the overhead removed: the grind block keeps what `finish` inside it
    # does not account for; shares are of the measured 1500; the rest is outside the tactics.
    def test_hotspots(self):
        repl = FixedRepl()
        profiler = TraceProfiler(LeanCompileTool(CASE, repl))
        logged = []
        found = main_hotspots(Store(), profiler, lambda *a, **k: logged.append(k), 0, top_k=5)
        self.assertEqual([(h["line"], h["end_line"], h["heartbeats"], h["share_pct"]) for h in found["hotspots"]],
                         [(4, 4, 570, 38.0), (6, 6, 292, 19.5), (3, 4, 280, 18.7), (2, 2, 95, 6.3), (5, 6, 3, 0.2)])
        self.assertEqual(logged[-1]["result"]["outside_tactics"], 260)
        sizes = found["length_regions"]
        self.assertEqual(sizes["candidate_id"], "candidate3")
        self.assertEqual([(r["line"], r["end_line"]) for r in sizes["regions"]], [(5, 6), (3, 4)])
        self.assertEqual(len(repl.sent), 1)  # size feedback reuses the same compile
        self.assertEqual(logged[-1]["result"]["length_regions"], sizes)
        self.assertTrue(repl.sent[0]["cmd"].startswith("#agent_trace_profile 0 in\ntheorem t : True :=\n  by"))

    # this is for: two identical sibling tactics where the first runs on two goals (the REPL lists it twice): its second
    # run stays with it instead of going to the identical tactic after it.
    def test_repeated_runs(self):
        tactics = [("simp", 4, 4, 4, 8), ("simp", 4, 4, 4, 8), ("simp", 5, 4, 5, 8)]
        trace = ["0\tElab.command\t80000\t\t10\t", "1\tElab.step\t70000\tby\t8\tby␤  simp␤  simp",
                 "2\tElab.step\t10000\tsimp\t1\tsimp", "2\tElab.step\t20000\tsimp\t1\tsimp",
                 "2\tElab.step\t40000\tsimp\t1\tsimp"]
        profiler = TraceProfiler(LeanCompileTool(CASE, FixedRepl(tactics, trace, 80)))
        spans = profiler.profile("by\n  simp\n  simp")["spans"]
        self.assertEqual([(s["line"], s["inclusive"], s["runs"]) for s in spans], [(2, 30, 2), (3, 40, 1)])

    # this is for: `cases r with (pre) | a => t | b => t`: `pre` runs before each alternative, so execution does not
    # follow source order; each `t` keeps its own run because the REPL's entries are in execution order (matching
    # by source order gave both runs to the first `t`).
    def test_interleaved_runs(self):
        tactics = [("cases r with (pre)\n  | a => t\n  | b => t", 4, 4, 6, 12), ("pre", 4, 18, 4, 21),
                   ("t", 5, 11, 5, 12), ("pre", 4, 18, 4, 21), ("t", 6, 11, 6, 12)]
        trace = ["0\tElab.command\t60000\t\t20\t",
                 "1\tElab.step\t55000\tby\t18\tby␤  cases r with (pre)␤  | a => t␤  | b => t",
                 "2\tElab.step\t54000\tcases\t16\tcases r with (pre)␤| a => t␤| b => t",
                 "3\tElab.step\t1000\tpre\t1\tpre", "3\tElab.step\t10000\tt\t1\tt",
                 "3\tElab.step\t1000\tpre\t1\tpre", "3\tElab.step\t30000\tt\t1\tt"]
        profiler = TraceProfiler(LeanCompileTool(CASE, FixedRepl(tactics, trace, 60)))
        spans = profiler.profile("by\n  cases r with (pre)\n  | a => t\n  | b => t")["spans"]
        self.assertEqual([(s["line"], s["inclusive"], s["own"], s["runs"]) for s in spans],
                         [(2, 54, 12, 1), (2, 2, 2, 2), (3, 10, 10, 1), (4, 30, 30, 1)])

    def test_size_regions_exclude_comments_wrappers_duplicates_and_overlaps(self):
        proof = "by\n  have h : True := by\n    trivial -- lots of comment words should not count\n  exact h"
        lines = proof.splitlines()
        def span(first, col, last, end_col):
            return {"line": first, "column": col, "end_line": last, "end_column": end_col}
        spans = [span(1, 0, 4, len(lines[3])), span(2, 2, 4, len(lines[3])),
                 span(2, 2, 3, len(lines[2])), span(3, 4, 3, 11),
                 span(4, 2, 4, len(lines[3])), span(4, 2, 4, len(lines[3])),
                 span(4, 99, 4, 100)]
        report = length_regions(proof, spans)
        self.assertEqual([(r["line"], r["end_line"]) for r in report["regions"]], [(2, 3), (4, 4)])
        clean = proof.replace(" -- lots of comment words should not count", "")
        clean_spans = [span(2, 2, 3, len(clean.splitlines()[2])), span(4, 2, 4, len(lines[3]))]
        other = length_regions(clean, clean_spans)
        self.assertEqual(report["proof_source_tokens_estimate"], other["proof_source_tokens_estimate"])
        self.assertEqual([r["source_tokens_estimate"] for r in report["regions"]],
                         [r["source_tokens_estimate"] for r in other["regions"]])
        self.assertLessEqual(sum(r["proof_share_pct_estimate"] for r in report["regions"]), 100)

    # this is for: a profile the last one's time per heartbeat says would take longer than its time is skipped.
    def test_skip_slow(self):
        repl = FixedRepl()
        profiler = TraceProfiler(LeanCompileTool(CASE, repl))
        profiler.seconds_per_heartbeat = 0.1
        self.assertIsNone(main_hotspots(Store(), profiler, lambda *a, **k: None, 0, seconds=60))
        self.assertEqual(repl.sent, [])


# this is for: a REPL that records the commands load_helper sends; the helper fails in the file's own context.
class HelperRepl(PersistentLeanRepl):
    # this is for: the base environment without starting Lean.
    def ensure_base(self):
        return 0

    # this is for: recording a command; a helper sent to the base environment fails, everything else loads.
    def send(self, payload, timeout=None):
        self.sent.append(payload)
        if payload.get("env") == 0:
            return {"messages": [{"severity": "error", "data": "Unknown constant `Lean.Elab.Command.CommandElab`"}]}
        return {"env": len(self.sent)}


class HelperImportTest(unittest.TestCase):
    def fallback(self, context):
        repl = HelperRepl(Path("."), ["repl"], context)
        repl.sent = []
        self.assertNotIn("messages", repl.load_helper("elab ..."))
        return repl.sent[1]["cmd"]

    def test_module_file_keeps_module_first_and_imports_lean_publicly(self):
        context = "/- Copyright -/\nmodule\n\nimport all Strata.DL.Lambda.Denote.LExprDenote\n\nnamespace Lambda\n"
        self.assertEqual(self.fallback(context), "/- Copyright -/\nmodule\npublic import Lean\n\n"
                         "import all Strata.DL.Lambda.Denote.LExprDenote\n\nnamespace Lambda\n")

    def test_plain_file_gets_import_lean_first(self):
        self.assertEqual(self.fallback("import Foo\n\nnamespace A\n"), "import Lean\nimport Foo\n\nnamespace A\n")


PROJECT = Path("/Users/kezhang/Desktop/projects/ai4verficoding/environments/repl/4.26")
BINARY = PROJECT / ".lake/build/bin/repl"


@unittest.skipUnless(BINARY.is_file() and shutil.which("lake"), "Requires the local Lean 4.26 REPL")
class LengthRegionLeanTest(unittest.TestCase):
    def test_real_unicode_source_positions_and_nested_blocks(self):
        proof = "by\n  have α : True := by\n    trivial\n  exact α"
        case = {"name": "balancedProof", "statement": "theorem balancedProof : True",
                "context": "import Lean", "reference_proof": proof}
        with PersistentLeanRepl(PROJECT, ["lake", "env", str(BINARY)], "import Lean",
                                timeout=15, startup_timeout=30) as repl:
            compiler = LeanCompileTool(case, repl)
            self.assertTrue(compiler.run(proof)["valid"])
            report = TraceProfiler(compiler).profile(proof)
            sizes = length_regions(proof, report["spans"])
            self.assertEqual([(r["line"], r["end_line"]) for r in sizes["regions"]], [(2, 3), (4, 4)])
            self.assertTrue(all("preview" not in row for row in sizes["regions"]))
            self.assertGreater(sizes["regions"][0]["source_tokens_estimate"],
                               sizes["regions"][1]["source_tokens_estimate"])
            self.assertLessEqual(sum(r["proof_share_pct_estimate"] for r in sizes["regions"]), 100)


if __name__ == "__main__":
    unittest.main()
