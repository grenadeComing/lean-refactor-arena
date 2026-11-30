# Version verification stops only when the remaining score bounds cannot win.
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from agent.candidates import Candidates
from agent.passes import verify_top_versions


def score(passed, combined=None):
    return {"zero_shot_pct": passed, "combined_pct": combined,
            "versions_passed": 2 if passed == 100 else 1,
            "versions_total": 2, "versions_checked": 1 if passed is None else 2}


def store_with_bounds(*bounds):
    return SimpleNamespace(entries=[{"candidate_id": f"candidate{i}", "valid": True,
        "metrics": {} if bound is None else {"length_reduction_pct": 3 * bound - 100,
                                               "heartbeat_reduction_pct": 0}}
        for i, bound in enumerate(bounds)])


def verify(store, results, **limits):
    checked, logged = [], []
    def verify_versions(ids):
        checked.extend(ids)
        return {cid: results[cid] for cid in ids}
    output = StringIO()
    with redirect_stdout(output):
        verify_top_versions(store, SimpleNamespace(verify_versions=verify_versions),
                            lambda event, **data: logged.append(data), **limits)
    return checked, logged[0], output.getvalue()


class VersionSummaryTest(unittest.TestCase):
    def test_only_reference_passes_and_remains_selected(self):
        with TemporaryDirectory() as temp:
            store = Candidates(Path(temp), "by trivial", {"valid": True})
            store.set_metrics("candidate0", {"valid": True, "length_reduction_pct": 0,
                                            "heartbeat_reduction_pct": 0, **score(100, 100 / 3)})
            checked, logged, output = verify(store, {"candidate0": score(100, 100 / 3)})
            self.assertEqual(checked, [])
            self.assertEqual(logged["args"]["stop_reason"], "score_bound")
            self.assertNotIn("no checked proof", output)
            self.assertTrue(logged["args"]["found_all_versions"])
            self.assertFalse(logged["args"]["found_nonreference_all_versions"])
            self.assertEqual(store.select_best()["candidate_id"], "candidate0")

    def test_top_proof_passes_no_need_to_check_three_losers(self):
        store = store_with_bounds(100 / 3, 71.61, 71.23, 63.31, 63.14)
        checked, logged, _ = verify(store, {"candidate0": score(100, 100 / 3),
                                          "candidate1": score(100, 71.61)})
        self.assertEqual(checked, ["candidate1"])
        self.assertEqual(logged["args"]["stop_reason"], "score_bound")

    def test_partial_version_success_does_not_hide_a_better_unchecked_proof(self):
        store = store_with_bounds(100 / 3, 80, 78, 60)
        # A complete ranking would hide candidates 2 and 3; their bounds still matter.
        store.entries[1]["metrics"].update(score(50, 63.33))
        checked, _, _ = verify(store, {"candidate0": score(100, 100 / 3),
                                      "candidate2": score(100, 78)})
        self.assertEqual(checked, ["candidate2"])

    def test_already_verified_winner_is_reported_without_rechecking_it(self):
        store = store_with_bounds(100 / 3, 80, 70)
        store.entries[1]["metrics"].update(score(100, 80))
        checked, logged, _ = verify(store, {"candidate0": score(100, 100 / 3)})
        self.assertEqual(checked, [])
        self.assertTrue(logged["args"]["found_nonreference_all_versions"])

    def test_failed_top_candidate_does_not_stop_the_search(self):
        store = store_with_bounds(100 / 3, 80, 78, 60)
        checked, _, _ = verify(store, {"candidate0": score(100, 100 / 3),
                                      "candidate1": score(50, 63.33), "candidate2": score(100, 78)})
        self.assertEqual(checked, ["candidate1", "candidate2"])

    def test_reference_is_checked_when_it_can_still_win(self):
        store = store_with_bounds(100 / 3, 40)
        checked, _, _ = verify(store, {"candidate1": score(50, 23.33),
                                      "candidate0": score(100, 100 / 3)})
        self.assertEqual(checked, ["candidate1", "candidate0"])

    def test_missing_measurements_cannot_be_pruned_and_limit_still_applies(self):
        store = store_with_bounds(*([None] * 7))
        checked, logged, _ = verify(store, {f"candidate{i}": score(None) for i in range(7)}, max_checked=3)
        self.assertEqual(checked, [f"candidate{i}" for i in range(4)])
        self.assertEqual(logged["args"]["stop_reason"], "candidate_limit")

    def test_unmeasured_reference_is_not_reported_as_a_failed_proof(self):
        checked, logged, output = verify(store_with_bounds(None), {"candidate0": score(None)})
        self.assertEqual(checked, ["candidate0"])
        self.assertIn("no checked proof confirmed", output)
        self.assertEqual(logged["result"]["candidate0"]["versions_checked"], 1)

    def test_expired_deadline_starts_no_verification(self):
        with mock.patch("agent.passes.time.monotonic", return_value=10):
            checked, logged, _ = verify(store_with_bounds(100 / 3, 80), {}, deadline=9)
        self.assertEqual(checked, [])
        self.assertEqual(logged["args"]["stop_reason"], "deadline")

    def test_deadline_between_candidates_keeps_completed_results(self):
        # Start, highest-bound candidate check, next candidate check, elapsed time.
        with mock.patch("agent.passes.time.monotonic", side_effect=[0, 0, 11, 11]):
            checked, logged, _ = verify(store_with_bounds(100 / 3, 80),
                                       {"candidate1": score(100, 80)}, deadline=10)
        self.assertEqual(checked, ["candidate1"])
        self.assertEqual(logged["args"]["stop_reason"], "deadline")
        self.assertEqual(logged["result"]["candidate1"]["combined_pct"], 80)


# Use the real candidate store and final selector: these are deadline regressions,
# not just assertions about the verifier's call order.
class IncompleteSelectionTest(unittest.TestCase):
    @staticmethod
    def metrics(length, heartbeat, states):
        total = len(states)
        passed = sum(s is True for s in states)
        complete = all(s is not None for s in states)
        zero = 100 * passed / total if complete else None
        return {"valid": True, "length_reduction_pct": length, "heartbeat_reduction_pct": heartbeat,
                "versions_total": total, "versions_passed": passed,
                "versions_checked": sum(s is not None for s in states),
                "versions": [{"version": str(i), "passed": state} for i, state in enumerate(states)],
                "evaluation_complete": complete, "zero_shot_pct": zero,
                "combined_pct": (length + heartbeat + zero) / 3 if complete else None}

    def make_store(self, directory, reference_states):
        store = Candidates(Path(directory), "by trivial", {"valid": True})
        store.set_metrics("candidate0", self.metrics(0, 0, reference_states))
        store.record("by exact True.intro", {"valid": True}, step=1)
        store.set_metrics("candidate1", self.metrics(60, 80, [True, None, None]))
        return store

    def test_deadline_before_any_check_selects_best_main_version_proof(self):
        with TemporaryDirectory() as temp:
            store = self.make_store(temp, [True, None, None])
            with mock.patch("agent.passes.time.monotonic", return_value=10):
                checked, _, _ = verify(store, {}, deadline=9)
            selected = store.select_best()
            self.assertEqual(checked, [])
            self.assertEqual(selected["candidate_id"], "candidate1")
            self.assertEqual(selected["selection_basis"], "combined_lower_bound")
            self.assertIsNone(selected["combined_pct"])
            self.assertFalse(selected["evaluation_complete"])
            self.assertAlmostEqual(selected["combined_lower_bound_pct"], (140 + 100 / 3) / 3)

    def test_complete_reference_does_not_discard_a_guaranteed_better_partial_proof(self):
        with TemporaryDirectory() as temp:
            store = self.make_store(temp, [True, True, True])
            # Agent-time ranking is unchanged; final selection fixes the deadline case.
            self.assertEqual(store.best["candidate_id"], "candidate0")
            self.assertEqual(store.select_best()["candidate_id"], "candidate1")
            self.assertIsNone(store.get("candidate1")["metrics"]["combined_pct"])

    def test_deadline_during_version_checks_keeps_partial_evidence(self):
        with TemporaryDirectory() as temp:
            store = self.make_store(temp, [True, True, True])
            clock, checked = [0], []
            def check(ids):
                self.assertEqual(ids, ["candidate1"])
                checked.extend(ids)
                metrics = self.metrics(60, 80, [True, False, None])
                store.set_metrics("candidate1", metrics)
                clock[0] = 11
                return {"candidate1": metrics}
            with mock.patch("agent.passes.time.monotonic", side_effect=lambda: clock[0]), redirect_stdout(StringIO()):
                verify_top_versions(store, SimpleNamespace(verify_versions=check), lambda *a, **k: None, deadline=10)
            selected = store.select_best()
            self.assertEqual(checked, ["candidate1"])
            self.assertEqual(selected["candidate_id"], "candidate1")
            self.assertIsNone(selected["combined_pct"])
            self.assertEqual(store.get("candidate1")["metrics"]["versions_passed"], 1)

    def test_unknown_versions_are_not_assumed_to_pass(self):
        with TemporaryDirectory() as temp:
            store = self.make_store(temp, [True, True, True])
            store.record("by constructor", {"valid": True}, step=2)
            store.set_metrics("candidate2", self.metrics(50, 50, [True, True, True]))
            # candidate1 could score 80, but its guaranteed score is only 57.78;
            # the completely verified candidate2 scores 66.67 and remains selected.
            selected = store.select_best()
            self.assertEqual(selected["candidate_id"], "candidate2")
            self.assertEqual(selected["selection_basis"], "combined_pct")
            self.assertTrue(selected["evaluation_complete"])


if __name__ == "__main__":
    unittest.main()
