# File: finalization respects one deadline across Lean calls and still saves a valid proof.
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agent.lean.repl import PersistentLeanRepl, ReplError, bounded_timeout
from agent.lean.versions import check_version
from agent.runner import run_problem
from agent.run_log import RunLog
from test_agent import Compiler, Scorer, ScriptedModel, CASE, BEST, NO_PASSES, reply
import settings


class FinalizationDeadlineTest(unittest.TestCase):
    def test_timeout_is_limited_and_expired_budget_raises(self):
        with mock.patch("agent.lean.repl.time.monotonic", return_value=10):
            self.assertEqual(bounded_timeout(300, 14), 4)
            self.assertEqual(bounded_timeout(2, 14), 2)
            self.assertEqual(bounded_timeout(300, None), 300)
            with self.assertRaises(TimeoutError):
                bounded_timeout(300, 10)

    def test_context_and_proof_share_one_version_deadline(self):
        for context_seconds, expected_calls in [(6, 2), (10, 1)]:
            with self.subTest(context_seconds=context_seconds), TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "lean-toolchain").write_text("leanprover/lean4:v1")
                clock, timeouts = [0], []
                def compile_file(*args, **kwargs):
                    timeouts.append(kwargs["timeout"])
                    clock[0] += context_seconds
                    return SimpleNamespace(returncode=0, stdout=json.dumps({
                        "data": "t does not depend on any axioms"}), stderr="")
                with mock.patch("agent.lean.versions.git_revision", return_value="rev"), \
                     mock.patch("agent.lean.versions.version_context", return_value=("", "")), \
                     mock.patch("agent.lean.repl.time.monotonic", side_effect=lambda: clock[0]), \
                     mock.patch("agent.lean.versions.subprocess.run", side_effect=compile_file):
                    result = check_version({"name": "t", "statement": "theorem t : True"},
                                           "by trivial", "v1", "rev", root, root / "out",
                                           timeout=300, deadline=10)
                self.assertEqual(len(timeouts), expected_calls)
                self.assertEqual(timeouts[0], 10)
                if expected_calls == 2:
                    self.assertEqual(timeouts[1], 4)
                    self.assertTrue(result["passed"])
                else:
                    self.assertIsNone(result["passed"])
                    self.assertIn("deadline", result["error"])

    def test_repl_deadline_interrupts_a_blocking_context_load(self):
        with TemporaryDirectory() as temp:
            with PersistentLeanRepl(Path(temp), [sys.executable, "-u", "-c",
                                    "import time; time.sleep(10)"], "", startup_timeout=10) as repl:
                started = time.monotonic()
                repl.deadline = started + 0.1
                with self.assertRaises(ReplError):
                    repl.ensure_base()
                self.assertLess(time.monotonic() - started, 2)
                self.assertIsNone(repl.process)
                with mock.patch("agent.lean.repl.subprocess.Popen") as launch:
                    with self.assertRaises(TimeoutError):
                        repl.ensure_base()
                    launch.assert_not_called()

    def test_expired_finalization_keeps_best_checked_proof_and_selection(self):
        with TemporaryDirectory() as temp:
            out = Path(temp)
            job = {"model": settings.MODEL, "max_replies": 1}
            compiler = Compiler()
            original_run = compiler.run
            def compile_then_expire(*args, **kwargs):
                result = original_run(*args, **kwargs)
                if compiler.last_proof == BEST:
                    job["deadline_unix"] = time.time() - 1
                return result
            compiler.run = compile_then_expire
            model = ScriptedModel([reply(("lean_compile", {"proof": BEST}))])
            with mock.patch.multiple(settings, **NO_PASSES), \
                 mock.patch("agent.runner.time_to_refine", return_value=False):
                result, proof = run_problem(CASE, job, compiler, model, RunLog(out), out,
                                           lean_search=False, scorer=Scorer)
            self.assertNotIn("error", result)
            self.assertTrue(result["valid"])
            self.assertEqual(result["selected_candidate_id"], "candidate1")
            self.assertIn(BEST, proof)
            self.assertEqual(json.loads((out / "candidates/selected.json").read_text())["candidate_id"],
                             "candidate1")
            events = [json.loads(line) for line in (out / "log.jsonl").read_text().splitlines()]
            self.assertTrue(any(e["event"] == "finalization_deadline" for e in events))
            verification = next(e for e in events if e.get("tool_name") == "verify_versions")
            self.assertEqual(verification["args"]["candidates"], [])


if __name__ == "__main__":
    unittest.main()
