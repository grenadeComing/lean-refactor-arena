# File: startup protections: Linux THP inheritance, bounded loading, reference timeout retries, the Lean limit set from
# the reference check time, and the guard accepting aesop's `unsafe` rule kind (a final reference proof uses it).

from concurrent.futures import ThreadPoolExecutor
import ctypes
import io
import json
from pathlib import Path
import queue
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run
import settings
from agent.run_log import RunLog
from agent.runner import run_problem
from agent.tools.lean_compile_tool import FORBIDDEN, proof_code
from test_agent import CASE, Compiler, Scorer


class StartupTest(unittest.TestCase):
    def test_thp_platform_and_error(self):
        with mock.patch.object(run.sys, 'platform', 'darwin'), mock.patch.object(run.ctypes, 'CDLL') as load:
            run.disable_thp()
            load.assert_not_called()
        with mock.patch.object(run.sys, 'platform', 'linux'), mock.patch.object(run.ctypes, 'CDLL') as load:
            load.return_value.prctl.return_value = -1
            with mock.patch.object(run.ctypes, 'get_errno', return_value=1), \
                    mock.patch.object(run.sys, 'stderr', new_callable=io.StringIO) as warning:
                run.disable_thp()
            self.assertEqual(len(warning.getvalue().splitlines()), 1)
            self.assertIn('Warning: cannot disable transparent huge pages:', warning.getvalue())
            self.assertIn('continuing.', warning.getvalue())
            load.return_value.prctl.assert_called_once_with(41, 1, 0, 0, 0)

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux prctl')
    def test_thp_is_disabled_across_exec(self):
        # Run in a child so the test runner's own memory policy remains unchanged.
        script = '''import ctypes, subprocess, sys, run
run.disable_thp()
child = "import ctypes; f=ctypes.CDLL(None).prctl; f.argtypes=[ctypes.c_int]+[ctypes.c_ulong]*4; print(f(42,0,0,0,0))"
print(subprocess.check_output([sys.executable, '-c', child], text=True).strip())
'''
        output = subprocess.check_output([sys.executable, '-c', script], cwd=run.ROOT, text=True)
        self.assertEqual(output.strip(), '1')

    def test_eight_loaders_release_on_ready_or_exit_not_whole_run(self):
        launched, children = queue.Queue(), []
        ending, stopping = threading.Event(), threading.Event()
        slots = threading.BoundedSemaphore(8)

        class Process:
            def __init__(self, args, **kwargs):
                self.folder = Path(args[-1]).parent
                self.exited = threading.Event()
                launched.put(self)

            def poll(self):
                return 0 if self.exited.is_set() or ending.is_set() else None

            def wait(self):
                if not ending.wait(10):
                    raise RuntimeError('test did not release workers')
                return 0

        with TemporaryDirectory() as temp, \
                mock.patch.object(run, 'select_environment', return_value={'project_root': temp}), \
                mock.patch.object(run, 'load_case', return_value=CASE), \
                mock.patch.object(run.subprocess, 'Popen', Process):
            out = Path(temp)
            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = [pool.submit(run.run_one, i, {'name': str(i), 'source': 's'}, out,
                                       out/'config.json', None, {}, {}, children, slots, stopping)
                           for i in range(1, 11)]
                try:
                    first = [launched.get(timeout=3) for _ in range(8)]
                    with self.assertRaises(queue.Empty):
                        launched.get(timeout=0.1)
                    (first[0].folder / 'run').mkdir()
                    (first[0].folder / 'run/startup_ready').touch()
                    launched.get(timeout=3)  # ninth starts while the first is still running
                    self.assertIsNone(first[0].poll())
                    first[1].exited.set()    # failed child also releases its slot without a marker
                    launched.get(timeout=3)
                finally:
                    ending.set()
                for future in futures:
                    future.result(timeout=3)
            self.assertEqual(len(children), 10)

    def test_interrupted_queued_problem_does_not_spawn(self):
        stopping = threading.Event()
        stopping.set()
        with TemporaryDirectory() as temp, \
                mock.patch.object(run, 'select_environment', return_value={'project_root': temp}), \
                mock.patch.object(run, 'load_case', return_value=CASE), \
                mock.patch.object(run.subprocess, 'Popen') as spawn:
            result = run.run_one(1, {'name': 'test', 'source': 's'}, Path(temp), Path(temp)/'config.json',
                                 None, {}, {}, [], threading.BoundedSemaphore(8), stopping)
            self.assertEqual(result['status'], 'interrupted')
            spawn.assert_not_called()

    def baseline(self, outcomes):
        temp = self.enterContext(TemporaryDirectory())
        out = Path(temp)
        compiler = Compiler()
        check = self.enterContext(mock.patch.object(compiler, 'run', side_effect=outcomes))
        result, _ = run_problem(CASE, {'model': settings.MODEL}, compiler, None, RunLog(out), out,
                                lean_search=False, scorer=Scorer)
        events = [json.loads(line) for line in (out/'log.jsonl').read_text().splitlines()]
        self.assertIsNone(compiler.repl.exchanges)
        return result, check.call_count, events, (out/'startup_ready').exists()

    def test_reference_timeout_then_success(self):
        for error in ('Lean REPL request timed out', 'Context failed to load: Lean REPL request timed out'):
            with self.subTest(error=error):
                result, count, events, ready = self.baseline([
                    {'ok': False, 'valid': False, 'error': error}, {'ok': True, 'valid': True}])
                self.assertTrue(result['valid'])
                self.assertEqual(count, 2)
                self.assertTrue(ready)
                self.assertEqual([e['attempt'] for e in events if e['event'] == 'baseline'], [1, 2])

    def test_reference_repeated_timeout_stops_after_three_attempts(self):
        result, count, _, ready = self.baseline([
            {'ok': False, 'valid': False, 'error': 'Lean REPL request timed out'}] * 3)
        self.assertEqual(count, 3)
        self.assertEqual(result['status'], 'baseline_failed')
        self.assertFalse(ready)

    def test_real_errors_are_not_retried(self):
        for error in ('Context failed to load: unknown module', 'Axiom audit failed', 'other error'):
            with self.subTest(error=error):
                result, count, _, ready = self.baseline([{'ok': False, 'valid': False, 'error': error}])
                self.assertEqual(count, 1)
                self.assertFalse(result['valid'])
                self.assertFalse(ready)

    def test_valid_reference_checked_once(self):
        result, count, _, ready = self.baseline([{'ok': True, 'valid': True}])
        self.assertTrue(result['valid'])
        self.assertEqual(count, 1)
        self.assertTrue(ready)

    # this is for: running the reference check that takes `sleep` seconds; returns the REPL limit during the check,
    # the problem's limit after it, and the logged lean_timeout events.
    def reference_limits(self, sleep):
        out = Path(self.enterContext(TemporaryDirectory()))
        compiler = Compiler()
        during = []

        # this is for: a valid reference check that records the REPL limit it ran under.
        def check(proof=None, proof_path=None):
            during.append(compiler.repl.timeout)
            time.sleep(sleep)
            return {'ok': True, 'valid': True}
        self.enterContext(mock.patch.object(compiler, 'run', side_effect=check))
        run_problem(CASE, {'model': settings.MODEL}, compiler, None, RunLog(out), out, lean_search=False, scorer=Scorer)
        events = [json.loads(line) for line in (out/'log.jsonl').read_text().splitlines()]
        return during, compiler.repl.timeout, [e for e in events if e['event'] == 'lean_timeout']

    def test_reference_runs_under_long_limit_and_fast_reference_keeps_default(self):
        during, after, logged = self.reference_limits(0)
        self.assertEqual(during, [settings.REFERENCE_TIMEOUT_SECONDS])
        self.assertEqual(after, settings.LEAN_TIMEOUT_SECONDS)
        self.assertEqual(logged[0]['seconds'], settings.LEAN_TIMEOUT_SECONDS)

    def test_slow_reference_raises_the_problem_limit(self):
        with mock.patch.object(settings, 'LEAN_TIMEOUT_PER_REFERENCE', 100000):
            _, after, logged = self.reference_limits(0.02)
        self.assertGreaterEqual(after, 2000)
        self.assertEqual(logged[0]['seconds'], round(after))

    def test_aesop_unsafe_rule_kind_is_allowed(self):
        self.assertIsNone(FORBIDDEN.search(proof_code("by\n  aesop (add unsafe (by rw [add_comm]))")))
        for proof in ("by\n  exact unsafeCast x", "by\n  def f := 1", "by\n  sorry"):
            self.assertIsNotNone(FORBIDDEN.search(proof_code(proof)))


if __name__ == '__main__':
    unittest.main()
