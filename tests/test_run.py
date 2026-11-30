# File: tests of run.py's step 7: every problem gets a proof in proofs.jsonl (its own, otherwise its reference), also
# when a problem failed or its thread raised; the summary's timeline.
# Run: python -m unittest discover tests

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run  # noqa: E402
from agent.problem import final_declaration  # noqa: E402

ROWS =[{"name": "A.a", "source": "s", "src": "theorem a : True := by trivial"},
        {"name": "B.b", "source": "s", "src": "theorem b : True := by\n  trivial"}]


class OutputsTest(unittest.TestCase):
    # this is for: a problem with a proof.lean submits it; one without (failed or stopped) submits its reference; the
    # timeline's hours come from run.py's times and the problems' request times.
    def test_own_proof_else_reference(self):
        with TemporaryDirectory() as temp:
            out = Path(temp)
            (out / "01_s/run").mkdir(parents=True)
            (out / "01_s/run/proof.lean").write_text("theorem a : True :=\n  trivial\n")
            times = {"clock_start": 1000.0, "run_started": 4600.0, "environments_ready": 6400.0}
            result = {"name": "A.a", "index": 1, "status": "deadline", "valid": True,
                      "times": {"first_request": 6760.0, "requests_stopped": 10360.0}}
            with mock.patch.object(run.time, "time", return_value=12160.0):
                summary = run.write_outputs(out, ROWS, {1: result}, times)
            proofs = [json.loads(line) for line in (out / "proofs.jsonl").read_text().splitlines()]
            self.assertEqual([p["name"] for p in proofs], ["A.a", "B.b"])
            self.assertEqual([p["proof"] for p in proofs],
                             ["theorem a : True :=\n  trivial", "theorem b : True := by\n  trivial"])
            self.assertEqual((summary["problems"], summary["finished"], summary["valid"]), (2, 1, 1))
            self.assertEqual(summary["timeline"]["hours"],
                             {"model_server": 1.0, "environments": 0.5, "reference_checks": 0.1, "inference": 1.0,
                              "final_passes_and_selection": 0.5, "total": 3.1})

    # this is for: an exception in one problem's thread is recorded, and the submission is still written in full.
    def test_a_failing_problem_does_not_stop_the_output(self):
        with TemporaryDirectory() as temp:
            problems, out = Path(temp) / "p.jsonl", Path(temp) / "out"
            problems.write_text("".join(json.dumps(r) + "\n" for r in ROWS))

            # this is for: a stand-in for run_one whose second problem raises.
            def one(index, row, *rest):
                if index == 2:
                    raise RuntimeError("boom")
                return {"name": row["name"], "index": index, "status": "reply_cap", "valid": False}
            argv = ["run.py", str(problems), "--envs", temp, "--out", str(out), "--replies", "1"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(run, "run_one", one), \
                    mock.patch.object(run, "prepare_environments"), \
                    mock.patch.object(run, "read_environments", return_value=(None, {})):
                run.main()
            self.assertEqual(len((out / "proofs.jsonl").read_text().splitlines()), 2)
            statuses = [json.loads(line)["status"] for line in (out / "results.jsonl").read_text().splitlines()]
            self.assertEqual(statuses, ["reply_cap", "runner_failed"])


class LayoutTest(unittest.TestCase):
    # this is for: the submitted text keeps `:=` and the proof's first line together and indents the rest; a selected
    # reference proof is submitted exactly as the benchmark gives it.
    def test_reference_layout(self):
        case = {"statement": "theorem a : True", "reference_proof": "by\n  trivial",
                "src": "theorem a : True := by\n  trivial"}
        self.assertEqual(final_declaration(case, "by\n  simp\n  rfl\n"), "theorem a : True := by\n    simp\n    rfl")
        self.assertEqual(final_declaration(case, "⟨_, rfl⟩"), "theorem a : True := ⟨_, rfl⟩")
        self.assertEqual(final_declaration(case, "by\n  trivial\n"), "theorem a : True := by\n  trivial")


if __name__ == "__main__":
    unittest.main()
