# Version verification stops only when the remaining score bounds cannot win.
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from agent.candidates import Candidates
from agent.passes import verify_top_versions, version_batch_size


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

    def test_no_fixed_candidate_limit_by_default(self):
        bounds = [100 / 3] + [80 - i / 10 for i in range(24)] + [70]
        results = {f"candidate{i}": score(50, bounds[i] - 50 / 3) for i in range(1, 25)}
        results["candidate25"] = score(100, 70)
        checked, logged, _ = verify(store_with_bounds(*bounds), results)
        self.assertEqual(checked, [f"candidate{i}" for i in range(1, 26)])
        self.assertEqual(logged["args"]["stop_reason"], "score_bound")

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


class ParallelBatchTest(unittest.TestCase):
    # this is for: running the selection with a scorer that records which candidates were compiled together.
    def run_batches(self, store, results, batch_size=3, clock=None, **limits):
        checked, batches = [], []
        def verify_versions(ids):
            checked.extend(ids)
            return {cid: results[cid] for cid in ids}
        def prefetch_versions(ids):
            batches.append(list(ids))
            if clock is not None:
                clock[0] = 11   # the batch's compiles end after the deadline (10)
        scorer = SimpleNamespace(verify_versions=verify_versions, prefetch_versions=prefetch_versions)
        logged = []
        with mock.patch("agent.passes.version_batch_size", return_value=batch_size), redirect_stdout(StringIO()):
            if clock is None:
                verify_top_versions(store, scorer, lambda event, **data: logged.append(data), **limits)
            else:
                with mock.patch("agent.passes.time.monotonic", side_effect=lambda: clock[0]):
                    verify_top_versions(store, scorer, lambda event, **data: logged.append(data), **limits)
        return checked, batches, logged[0]

    def test_no_batches_when_the_top_candidate_passes_every_version(self):
        store = store_with_bounds(100 / 3, 90, 85)
        checked, batches, logged = self.run_batches(store, {"candidate1": score(100, 90)})
        self.assertEqual(checked, ["candidate1"])
        self.assertEqual(batches, [])
        self.assertEqual(logged["args"]["batch_sizes"], [])

    def test_batches_after_the_top_fails_and_the_same_candidates_are_recorded(self):
        store = store_with_bounds(100 / 3, 90, 85, 80, 75, 70)
        results = {"candidate1": score(50, 70), "candidate2": score(50, 66),
                   "candidate3": score(100, 80), "candidate4": score(100, 75)}
        sequential, _, _ = verify(store, results)
        checked, batches, logged = self.run_batches(store, results)
        self.assertEqual(checked, sequential)
        self.assertEqual(checked, ["candidate1", "candidate2", "candidate3"])
        self.assertEqual(batches, [["candidate2", "candidate3", "candidate4"]])
        self.assertEqual(logged["args"]["stop_reason"], "score_bound")

    def test_a_batch_only_holds_candidates_that_can_still_win(self):
        store = store_with_bounds(100 / 3, 90, 85, 60, 55)
        results = {"candidate1": score(50, 70), "candidate2": score(50, 66)}
        checked, batches, _ = self.run_batches(store, results, batch_size=6)
        self.assertEqual(batches, [["candidate2"]])
        self.assertEqual(checked, ["candidate1", "candidate2"])

    def test_a_batch_compiled_past_the_deadline_is_still_recorded(self):
        store = store_with_bounds(100 / 3, 90, 85, 80, 75)
        results = {"candidate1": score(50, 70), "candidate2": score(50, 65),
                   "candidate3": score(50, 62), "candidate4": score(100, 75)}
        checked, batches, logged = self.run_batches(store, results, clock=[0], deadline=10)
        self.assertEqual(batches, [["candidate2", "candidate3", "candidate4"]])
        # All three compiled candidates are recorded (candidate4 passes every version and wins); only then does the
        # deadline stop the loop at the next, uncompiled candidate.
        self.assertEqual(checked, ["candidate1", "candidate2", "candidate3", "candidate4"])
        self.assertEqual(logged["args"]["stop_reason"], "deadline")

    def test_no_new_batch_after_the_deadline(self):
        store = store_with_bounds(100 / 3, 90, 85, 80, 75)
        results = {"candidate1": score(50, 70), "candidate2": score(50, 65)}
        checked, batches, logged = self.run_batches(store, results, batch_size=1, clock=[0], deadline=10)
        self.assertEqual(batches, [["candidate2"]])
        self.assertEqual(checked, ["candidate1", "candidate2"])
        self.assertEqual(logged["args"]["stop_reason"], "deadline")


class BatchSizeTest(unittest.TestCase):
    # this is for: the batch size with the given free memory (GB), cores and load.
    def size(self, free_gb, cores=64, load=10):
        meminfo = f"MemTotal: 1056328368 kB\nMemAvailable: {int(free_gb * 2**20)} kB\n"
        with mock.patch("agent.passes.open", mock.mock_open(read_data=meminfo), create=True), \
                mock.patch("agent.passes.os.cpu_count", return_value=cores), \
                mock.patch("agent.passes.os.getloadavg", return_value=(load, load, load)):
            return version_batch_size()

    def test_limits(self):
        self.assertEqual(self.size(755), 6)              # szhpc tonight: plenty of memory and idle cores
        self.assertEqual(self.size(200), 5)              # (200 - 64) // 24
        self.assertEqual(self.size(100), 1)              # little memory: one at a time
        self.assertEqual(self.size(30), 1)
        self.assertEqual(self.size(755, load=60), 1)     # busy cores: one at a time
        self.assertEqual(self.size(755, load=34), 5)     # (64 - 34) // 6

    def test_no_meminfo_means_one_at_a_time(self):
        with mock.patch("agent.passes.open", side_effect=OSError, create=True):
            self.assertEqual(version_batch_size(), 1)


if __name__ == "__main__":
    unittest.main()
