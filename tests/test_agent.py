# File: tests of the agent loop (agent/runner.py) with a scripted model and a fake Lean: candidates and selection,
# the reply cap and the deadline, the switch to refinement, context rebuilds, draft checks, check-only mode,
# retries, and the target-absence check of lean_compile.
# Run: cd tests && python -m unittest   (from the repository root: python -m unittest discover tests)

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import settings  # noqa: E402
from agent import model  # noqa: E402
from agent.lean.repl import ReplError  # noqa: E402
from agent.lean.scoring import CandidateScorer  # noqa: E402
from agent.run_log import RunLog  # noqa: E402
from agent.runner import run_problem  # noqa: E402
from agent.tools import LeanCompileTool  # noqa: E402

REFERENCE, FIRST, BEST, INVALID = "by exact reference", "by exact first", "by exact best", "by exact missing"
MEASUREMENTS = {REFERENCE: (100, 1000), FIRST: (90, 200), BEST: (30, 300), INVALID: (2, None)}
CASE = {"name": "Test.example", "source": "test", "statement": "theorem example : True", "context": "",
        "reference_proof": REFERENCE, "version_info": [{"v1": "rev1"}]}
NO_PASSES = {"HEARTBEAT_PASS_AT_REBUILD_SECONDS": 0, "LENGTH_PASS_AT_REBUILD_SECONDS": 0,
             "FINAL_HEARTBEAT_PASS_SECONDS": 0, "FINAL_LENGTH_PASS_SECONDS": 0}


# this is for: one model reply that calls the given tools, as (name, arguments) pairs.
def reply(*calls):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(calls)]}


# this is for: a fake model server that streams scripted replies (one chunk each) and records every request.
class ScriptedModel:
    # this is for: the replies to send and the input size to report for each.
    def __init__(self, replies, inputs=100):
        self.replies, self.requests = iter(replies), []
        self.inputs = inputs if isinstance(inputs, list) else [inputs] * len(replies)
        self.chat = SimpleNamespace(completions=self)
        self.models = SimpleNamespace(list=lambda: [])

    # this is for: one streamed reply, shaped like what the OpenAI client returns.
    def create(self, **body):
        self.requests.append(json.loads(json.dumps({k: v for k, v in body.items() if k != "stream_options"})))
        message = next(self.replies)
        delta = {"content": message.get("content") or "", "reasoning_content": message.get("reasoning") or "",
                 "tool_calls": [{**call, "index": i} for i, call in enumerate(message.get("tool_calls") or [])]}
        chunk = {"choices": [{"delta": delta, "finish_reason": "tool_calls"}],
                 "usage": {"prompt_tokens": self.inputs[len(self.requests) - 1], "completion_tokens": 10}}
        return [SimpleNamespace(model_dump=lambda **_: chunk)]


# this is for: a fake lean_compile: every proof compiles except INVALID; nothing runs Lean.
class Compiler(LeanCompileTool):
    # this is for: the fake problem and a fake REPL.
    def __init__(self):
        super().__init__(CASE, SimpleNamespace(exchanges=None, generation=0))
        self.checked = []

    # this is for: a real source span for whole-proof replacement tests; local replay is unavailable.
    def elaborate(self, proof, all_tactics=True):
        return {"tactics": [{"pos": {"line": 2, "column": 5},
                             "endPos": {"line": 2, "column": len(proof) + 2},
                             "tactic": proof[3:], "goals": "⊢ True"}]}

    # this is for: a check without Lean.
    def run(self, proof=None, proof_path=None):
        self.last_proof = self.resolve_proof(proof, proof_path)
        self.checked.append(self.last_proof)
        return {"ok": True, "valid": self.last_proof != INVALID}


# this is for: a fake scorer with fixed tokens and heartbeats per proof and one Lean version.
class Scorer(CandidateScorer):
    # this is for: the real scorer with an empty environments config.
    def __init__(self, compiler, candidates):
        path = Path(candidates.directory) / "envs.json"
        path.write_text(json.dumps({"projects": {}, "repls": {}}))
        super().__init__(compiler, candidates, path)

    # this is for: a fixed environment identity.
    def environment(self):
        return {"version": "v1", "revision": "rev1", "project_root": "scripted"}

    # this is for: fixed measurements instead of Lean.
    def measure(self, proof, environment):
        tokens, heartbeats = MEASUREMENTS[proof]
        return {"valid": proof != INVALID, "tokens": tokens, "heartbeats": heartbeats}


# this is for: running one problem with scripted replies; returns the result, proof, model, compiler and log events.
def run(replies, job=None, inputs=100, client=True):
    temp = TemporaryDirectory()
    out = Path(temp.name)
    fake = ScriptedModel(replies, inputs) if client else None
    compiler = Compiler()
    job = {"model": settings.MODEL, "max_replies": len(replies), **(job or {})}
    with mock.patch.multiple(settings, **NO_PASSES):
        result, proof = run_problem(CASE, job, compiler, fake, RunLog(out), out, lean_search=False, scorer=Scorer)
    events = [json.loads(line) for line in (out / "log.jsonl").read_text().splitlines()]
    return temp, result, proof, fake, compiler, events


class LoopTest(unittest.TestCase):
    # this is for: valid checks become scored candidates, the best one is selected, and the reply cap ends the run.
    def test_candidates_selection_and_reply_cap(self):
        temp, result, proof, fake, _, events = run([reply(("lean_compile", {"proof": FIRST})),
                                                    reply(("lean_compile", {"proof": BEST}))])
        with temp:
            self.assertEqual(result["status"], "reply_cap")
            self.assertEqual(result["selected_candidate_id"], "candidate2")
            self.assertEqual(proof, "theorem example : True := by exact best")
            self.assertEqual(len(fake.requests), 2)
            self.assertTrue(all(r["tool_choice"] == "auto" and r["stream"] for r in fake.requests))
            self.assertLessEqual(result["times"]["first_request"], result["times"]["requests_stopped"])

    def test_batch_scores_every_proof_and_applies_best_not_first_or_last(self):
        temp, result, proof, fake, compiler, events = run([
            reply(("lean_try", {"line": 1, "candidates": ["exact first", "exact best", "exact missing"],
                                "apply_to": "workspace/main.lean"})), reply()], job={"max_replies": 10})
        with temp:
            out = Path(temp.name)
            self.assertEqual((out / "workspace/main.lean").read_text().strip(), BEST)
            entries = json.loads((out / "candidates/index.json").read_text())
            self.assertEqual(len(entries), 4)
            self.assertEqual([e["valid"] for e in entries], [True, True, True, False])
            self.assertTrue(all(e["metrics"] is not None for e in entries[:3]))
            self.assertEqual(result["selected_candidate_id"], "candidate2")
            call = next(e["result"] for e in events if e["event"] == "tool")
            self.assertEqual(call["brief"]["applied"]["attempt"], 1)
            self.assertEqual(call["best_candidate_id"], "candidate2")
            self.assertEqual(call["candidate_count"], 3)
            self.assertIn("combined_pct", call["score"])
            feedback = [m for m in fake.requests[1]["messages"] if m["role"] == "tool"]
            visible = json.loads(feedback[0]["content"])
            self.assertEqual(len(visible["brief"]["attempts"]), 3)
            self.assertEqual(visible["score"]["combined_pct"], call["score"]["combined_pct"])
            self.assertIsNone(compiler.last_proof)

    def test_batch_all_invalid_does_not_overwrite_draft_or_reuse_stale_checks(self):
        temp, _, _, _, _, events = run([
            reply(("write_file", {"path": "workspace/main.lean", "content": FIRST})),
            reply(("lean_try", {"line": 1, "candidates": ["exact missing"], "apply_to": "workspace/main.lean"})),
            reply(("lean_try", {"wrong_argument": True}))])
        with temp:
            self.assertEqual((Path(temp.name) / "workspace/main.lean").read_text().strip(), FIRST)
            calls = [e["result"] for e in events if e["event"] == "tool"]
            self.assertFalse(calls[1]["brief"]["applied"]["applied"])
            self.assertFalse(calls[2]["ok"])
            self.assertNotIn("candidate_id", calls[2])

    def test_length_feedback_reaches_model_and_batch_failures_reach_checkpoint(self):
        sizes = {"candidate_id": "candidate2", "regions": [{"line": 1, "source_tokens_estimate": 3}]}
        profile = {"candidate_id": "candidate2", "hotspots": [], "length_regions": sizes}
        with mock.patch("agent.runner.main_hotspots", return_value=profile):
            temp, _, _, fake, _, events = run([
                reply(("lean_try", {"line": 1, "candidates": ["exact missing", "exact best"],
                                    "apply_to": "workspace/main.lean"})), reply()], job={"max_replies": 10})
        with temp:
            from agent.context import handoff_history
            failures, _, _ = handoff_history(events, 2)
            self.assertEqual(failures[0]["candidate_id"], "candidate1")
            self.assertEqual(failures[0]["proof_path"], "candidates/candidate1.lean")
            visible = json.loads(next(m["content"] for m in fake.requests[1]["messages"] if m["role"] == "tool"))
            self.assertEqual(visible["best_length_regions"], sizes)

    # this is for: the model's history keeps only role, text and tool calls (no thinking text).
    def test_reasoning_is_not_kept_in_the_history(self):
        message = {**reply(("lean_compile", {"proof": FIRST})), "reasoning": "long thinking"}
        temp, _, _, fake, _, events = run([message, reply(("lean_compile", {"proof": BEST}))], job={"max_replies": 10})
        with temp:
            response = [e for e in events if e["event"] == "response"][0]["response"]
            self.assertEqual(response["choices"][0]["message"]["reasoning"], "long thinking")   # kept in the log
            self.assertEqual(fake.requests[1]["messages"][2]["role"], "assistant")
            self.assertNotIn("reasoning", fake.requests[1]["messages"][2])                       # not in the history

    # this is for: a written .lean draft is checked in the same reply, unless that reply checks it itself.
    def test_written_draft_is_checked_once(self):
        temp, _, _, _, compiler, events = run([
            reply(("write_file", {"path": "workspace/a.lean", "content": FIRST})),
            reply(("write_file", {"path": "workspace/b.lean", "content": BEST}),
                  ("lean_compile", {"proof_path": "workspace/b.lean"}))])
        with temp:
            self.assertEqual(compiler.checked.count(FIRST), 1)
            self.assertEqual(compiler.checked.count(BEST), 1)
            first = [e for e in events if e["event"] == "tool"][0]["result"]
            self.assertEqual(first["written"]["path"], "workspace/a.lean")
            self.assertTrue(first["valid"])

    # this is for: in reply-cap mode the switch to refinement comes after 60% of the replies, with a checkpoint.
    def test_refinement_after_60_percent_of_the_replies(self):
        replies = [reply(("lean_compile", {"proof": FIRST}))] * 4 + [reply(("lean_compile", {"proof": BEST}))]
        temp, result, _, fake, _, _ = run(replies)
        with temp:
            self.assertEqual(result["phase"], "refinement")
            self.assertEqual(result["phase_transition"]["step"], 3)   # int(0.6 * 5)
            checkpoint = json.loads(fake.requests[3]["messages"][1]["content"])
            self.assertEqual(checkpoint["phase"], "refinement")
            self.assertIn("verified_names", checkpoint)
            self.assertTrue(checkpoint["main_candidate"]["proof"].startswith("1| by"))

    # this is for: at 85% of 80k tokens the model is asked to update its notes; at 80k the context is rebuilt.
    def test_notes_reminder_then_context_rebuild(self):
        replies = [reply(("lean_compile", {"proof": FIRST}))] * 3
        temp, result, _, fake, _, events = run(replies, job={"max_replies": 100}, inputs=[68000, 81000, 1000])
        with temp:
            controls = [e["content"] for e in events if e["event"] == "control"]
            self.assertIn("workspace/notes.md", controls[0])
            rebuild = [e for e in events if e["event"] == "context_rebuild"]
            self.assertEqual((len(rebuild), rebuild[0]["step"], rebuild[0]["phase"]), (1, 2, "discovery"))

    def test_checkpoint_above_soft_target_continues_and_can_find_a_new_best(self):
        from agent.context import rebuilt_messages as rebuild
        def large_checkpoint(saved, specs, stage):
            saved = {**saved, "main_candidate": {**saved["main_candidate"], "proof": "x" * 50000}}
            return rebuild(saved, specs, stage)
        with mock.patch("agent.runner.rebuilt_messages", side_effect=large_checkpoint), \
             mock.patch("agent.runner.time_to_refine", return_value=False):
            temp, result, _, fake, _, events = run([
                reply(("lean_compile", {"proof": FIRST})), reply(),
                reply(("lean_compile", {"proof": BEST}))],
                job={"max_replies": 3}, inputs=[68000, 81000, 1000])
        with temp:
            rebuilds = [e for e in events if e["event"] in ("context_rebuild", "phase_transition")]
            self.assertTrue(rebuilds)
            self.assertTrue(all(e["checkpoint_target_exceeded"] for e in rebuilds))
            self.assertEqual(len(fake.requests), 3)
            self.assertEqual(result["status"], "reply_cap")
            self.assertEqual(result["selected_candidate_id"], "candidate2")
            self.assertFalse(any(e.get("reason") == "checkpoint_too_large" for e in events))

    def test_request_hard_limit_is_still_enforced(self):
        with mock.patch("settings.MAX_INPUT_TOKENS", 10):
            temp, result, _, fake, _, _ = run([reply()])
        with temp:
            self.assertEqual(fake.requests, [])
            self.assertEqual(result["status"], "context_limit")

    # this is for: in deadline mode no request is sent once the deadline minus the margin has passed.
    def test_deadline_stops_requests(self):
        now = time.time()
        temp, result, _, fake, _, _ = run([reply(("lean_compile", {"proof": FIRST}))],
                                          job={"max_replies": None, "run_started_unix": now - 7200,
                                               "deadline_unix": now + 60})
        with temp:
            self.assertEqual((result["status"], fake.requests), ("deadline", []))

    # this is for: check-only mode (no model): the reference is checked and scored, nothing else.
    def test_check_only(self):
        temp, result, _, _, compiler, _ = run([], client=False)
        with temp:
            self.assertEqual((result["status"], result["valid"]), ("verified_reference", True))
            self.assertEqual(compiler.checked, [REFERENCE])

    # this is for: a tool the model invents gets an error back instead of crashing the run.
    def test_unknown_tool(self):
        temp, result, _, _, _, events = run([reply(("lean_profile", {"proof": FIRST}))])
        with temp:
            tool = [e for e in events if e["event"] == "tool"][0]["result"]
            self.assertIn("not an available tool", tool["error"])
            self.assertEqual(result["status"], "reply_cap")


class ServerWaitTest(unittest.TestCase):
    # this is for: a problem waits while the model server is still loading, and gives up at its stop time.
    def test_wait_for_server(self):
        answers = iter([ConnectionError("refused"), ConnectionError("refused"), []])
        def models_list():
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        client, events = SimpleNamespace(models=SimpleNamespace(list=models_list)), []
        log = lambda event, **data: events.append((event, data))
        self.assertTrue(model.wait_for_server(client, log, interval=0))
        down = SimpleNamespace(models=SimpleNamespace(list=lambda: (_ for _ in ()).throw(ConnectionError("refused"))))
        self.assertFalse(model.wait_for_server(down, log, stop=time.time() - 1, interval=0))
        self.assertEqual(events[-1][1]["ready"], False)


class RetryTest(unittest.TestCase):
    # this is for: which errors are retried: rate limits, server errors, stream errors with known messages,
    # dropped connections; not quota errors or other errors.
    def test_retryable(self):
        error = lambda name, code=None, text="": type(name, (Exception,), {"status_code": code, "body": text})(text)
        self.assertEqual(model.retryable(error("RateLimitError", 429, "Throttling")), "rate limit")
        self.assertIsNone(model.retryable(error("RateLimitError", 429, "insufficient_quota")))
        self.assertEqual(model.retryable(error("InternalServerError", 503)), "server error")
        self.assertEqual(model.retryable(error("APIError", None, "[Too many requests.]")), "error inside the stream")
        self.assertIsNone(model.retryable(error("APIError", None, "something else")))
        self.assertEqual(model.retryable(error("APIConnectionError")), "connection dropped")
        self.assertIsNone(model.retryable(error("BadRequestError", 400, "bad")))


# this is for: a REPL stand-in that answers the target-absence #check with the given message.
class CheckRepl:
    generation = 0

    # this is for: the message the #check of the target returns (None: no error, the target exists).
    def __init__(self, message):
        self.message, self.sent = message, []

    # this is for: the REPL's context environment id.
    def ensure_base(self):
        return 0

    # this is for: answering #check with the message, anything else with success.
    def send(self, command):
        self.sent.append(command["cmd"])
        if command["cmd"].startswith("#check"):
            return {"messages": [] if self.message is None else [{"severity": "error", "data": self.message}]}
        return {"messages": [], "env": 1}


class TargetAbsenceTest(unittest.TestCase):
    # this is for: lean_compile proceeds when #check of the target says unknown name or invalid field (a term named
    # like the target's namespace, e.g. physlib's def IdealGas next to namespace IdealGas).
    def test_unknown_name_or_field_access_means_absent(self):
        for message in ("unknown identifier 'IdealGas.partitionZ_eq'",
                        "invalid field 'partitionZ_eq', the environment does not contain 'NVEHamiltonian.partitionZ_eq'"):
            repl = CheckRepl(message)
            LeanCompileTool({**CASE, "name": "IdealGas.partitionZ_eq", "declaration_prefix": ""}, repl).elaborate("by\n  trivial")
            self.assertEqual(len(repl.sent), 2, message)

    # this is for: any other answer stops the check and shows Lean's message.
    def test_other_answers_stop_and_show_lean_output(self):
        for message, shown in ((None, "no message"), ("unknown universe level 'u'", "unknown universe level 'u'")):
            tool = LeanCompileTool({**CASE, "declaration_prefix": ""}, CheckRepl(message))
            with self.assertRaisesRegex(ReplError, "Target already exists") as raised:
                tool.elaborate("by\n  trivial")
            self.assertIn(f"gave: {shown}", str(raised.exception))


class CommentsTest(unittest.TestCase):
    # this is for: the repository rule that every file and function says what it is for.
    def test_every_file_and_function_is_commented(self):
        import check_comments
        with mock.patch("builtins.print"):
            self.assertEqual(check_comments.main(), 0)


if __name__ == "__main__":
    unittest.main()
