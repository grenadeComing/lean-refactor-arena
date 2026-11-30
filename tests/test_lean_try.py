# File: Check tactic sequences against the actual local Lean REPL, without model calls.
# Uses the local Lean 4.26 REPL checkout (skipped where it does not exist).

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pathlib import Path
import shutil
import unittest
from tempfile import TemporaryDirectory

from agent.candidates import Candidates

from agent.lean.repl import PersistentLeanRepl
from agent.tools import LeanCompileTool, LeanTryTool


PROJECT = Path("/Users/kezhang/Desktop/projects/ai4verficoding/environments/repl/4.26")
BINARY = PROJECT / ".lake/build/bin/repl"


@unittest.skipUnless(BINARY.is_file() and shutil.which("lake"), "Requires the local Lean 4.26 REPL")
class LeanTrySequenceTest(unittest.TestCase):
    def setUp(self):
        self.repl = PersistentLeanRepl(PROJECT, ["lake", "env", str(BINARY)], "import Lean",
                                       timeout=15, startup_timeout=30)
        self.case = {"name": "sequenceTest", "statement": "theorem sequenceTest : True → True",
                     "reference_proof": "by\n  intro h\n  exact h"}
        self.compiler = LeanCompileTool(self.case, self.repl)
        self.tool = LeanTryTool(self.compiler)

    def tearDown(self):
        self.repl.close()

    def test_single_semicolon_and_multiline_tactics_match_full_proofs(self):
        snippets = ["exact fun h => h", "intro h; exact h", "intro h\nexact h",
                    "-- introduce the hypothesis\nintro h\nexact h"]
        result = self.tool.run(tactic_index=0, candidates=snippets)
        self.assertTrue(result["ok"], result)
        self.assertEqual([a["tactic"] for a in result["attempts"]], snippets)
        for attempt in result["attempts"]:
            self.assertTrue(attempt["goals_closed"], attempt)
            checked = self.compiler.run("by\n" + "\n".join("  " + l for l in attempt["tactic"].splitlines()))
            self.assertTrue(checked["valid"], checked)

    def test_partial_and_failed_attempts_keep_goals_and_do_not_affect_next_attempt(self):
        result = self.tool.run(tactic_index=0, candidates=["intro h", "intro h; exact missingProof", "intro h; exact h"])
        partial, failed, passed = result["attempts"]
        self.assertTrue(partial["ok"], partial)
        self.assertFalse(partial["goals_closed"])
        self.assertTrue(partial["goals"])
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["goals_closed"])
        self.assertTrue(failed["errors"])
        self.assertTrue(passed["goals_closed"], passed)

    def test_nested_branches_and_goal_combinators(self):
        case = {"name": "branchTest", "statement": "theorem branchTest : True ∧ True",
                "reference_proof": "by constructor <;> trivial"}
        tool = LeanTryTool(LeanCompileTool(case, self.repl))
        result = tool.run(tactic_index=0, candidates=["constructor\n· trivial\n· trivial", "constructor <;> trivial"])
        self.assertTrue(result["ok"], result)
        self.assertTrue(all(a["goals_closed"] for a in result["attempts"]), result)

    def test_apply_checks_full_proofs_without_local_goal_equivalence(self):
        with TemporaryDirectory() as temp:
            self.compiler.directory = Path(temp).resolve()
            store = Candidates(Path(temp), self.case["reference_proof"], {"valid": True})
            snippets = ["intro h; have extra : True := h", "intro x", "intro h"]
            result = self.tool.run(line=2, candidates=snippets, apply_to="workspace/main.lean")
            self.assertTrue(result["ok"], result)
            self.assertEqual([check[3]["valid"] for check in self.tool.checked_proofs], [True, False, True])
            scored = []
            def score(cid):
                scored.append(cid)
                metrics = {"valid": True, "combined_pct": 80 if "extra" in store.proof(cid) else 10}
                store.set_metrics(cid, metrics)
                return {"score": metrics}
            self.tool.finish_apply(result, store, score, 1, "batch")
            self.assertEqual(len(scored), 2)
            self.assertEqual(result["brief"]["applied"]["attempt"], 0)
            chosen = (Path(temp) / "workspace/main.lean").read_text()
            self.assertIn("extra", chosen)
            self.assertTrue(self.compiler.run(chosen)["valid"])
            self.assertEqual(len(result["brief"]["attempts"]), 3)

    def test_valid_unmeasured_batch_leaves_draft_unchanged(self):
        with TemporaryDirectory() as temp:
            self.compiler.directory = Path(temp).resolve()
            draft = Path(temp) / "workspace/main.lean"
            draft.parent.mkdir()
            draft.write_text(self.case["reference_proof"])
            store = Candidates(Path(temp), self.case["reference_proof"], {"valid": True})
            result = self.tool.run(line=3, candidates=["trivial"], apply_to="workspace/main.lean")
            self.tool.finish_apply(result, store, lambda cid: {}, 1, "unmeasured")
            self.assertFalse(result["brief"]["applied"]["applied"])
            self.assertTrue(result["brief"]["attempts"][0]["valid"])
            self.assertEqual(draft.read_text(), self.case["reference_proof"])
            self.assertEqual(len(store.entries), 2)


if __name__ == "__main__":
    unittest.main()
