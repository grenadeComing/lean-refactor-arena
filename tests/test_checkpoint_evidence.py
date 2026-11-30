# File: regression tests for batch diagnostics, bounded failed drafts and rebuild evidence.
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from agent.candidates import Candidates
from agent.context import checkpoint, exploration_candidate, handoff_history, rebuilt_messages
import settings


CASE = {'statement': 'theorem t : True', 'context': ''}
GOAL = {'line': 2, 'tactic_index': 0, 'goals': {'goal_count': 1, 'goals': [{'target': '⊢ True'}]}}


def event(name, args, result, step=1):
    return {'event': 'tool', 'step': step, 'call': {'function': {'name': name, 'arguments': json.dumps(args)}},
            'result': result}


class CheckpointEvidenceTest(unittest.TestCase):
    def test_batch_failures_survive_successful_sibling_and_all_failed_result(self):
        rows = [{'candidate_id': 'candidate1', 'valid': False, 'error': "unknown identifier 'missing'",
                 'output_path': 'tool_outputs/trial1.txt', 'goal_at_first_error': GOAL},
                {'candidate_id': 'candidate2', 'valid': True, 'score': {'combined_pct': 60}},
                {'candidate_id': 'candidate3', 'valid': False, 'error': 'type mismatch',
                 'output_path': 'tool_outputs/trial3.txt'}]
        result = {'valid': True, 'candidate_id': 'candidate2', 'brief': {'mode': 'whole_proof', 'attempts': rows}}
        e = event('lean_try', {'apply_to': 'workspace/main.lean'}, result)
        failures, names, _ = handoff_history([e], 1)
        self.assertEqual([f['candidate_id'] for f in failures], ['candidate1', 'candidate3'])
        self.assertEqual(failures[0]['proof_path'], 'candidates/candidate1.lean')
        self.assertEqual(failures[0]['goal_at_first_error'], GOAL)
        self.assertEqual(names, ['missing'])
        result.update(valid=False)
        result['brief']['attempts'] = rows[:1]
        failures, _, _ = handoff_history([e], 1)
        self.assertIn('missing', failures[0]['first_error'])
        self.assertEqual(failures[0]['output_path'], 'tool_outputs/trial1.txt')

    def test_write_checks_runner_checks_and_malformed_calls(self):
        result = {'valid': False, 'candidate_id': 'candidate1', 'brief': {'errors': [{'line': 4, 'message': 'bad'}]}}
        a = event('write_file', {'path': 'workspace/alternative.lean'}, result)
        b = {'event': 'runner_tool', 'step': 2, 'tool_name': 'lean_compile', 'args': {}, 'result': result}
        bad = event('lean_compile', [], {'ok': False})
        future = event('lean_compile', {}, result, step=3)
        failures, _, _ = handoff_history([a, b, bad, future], 2)
        self.assertEqual([f['step'] for f in failures], [1, 2])
        self.assertEqual(failures[0]['line'], 4)

    def test_latest_still_present_failed_draft_is_preserved_but_never_selected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Candidates(root, 'by trivial', {'valid': True})
            store.set_metrics('candidate0', {'valid': True, 'combined_pct': 33.33})
            (root / 'workspace').mkdir()
            checks = []
            for i in (1, 2):
                proof = f'by\n  exact missing{i}'
                check = {'valid': False, 'brief': {'errors': [{'line': 2, 'message': f'unknown identifier missing{i}'}],
                                                  'goal_at_first_error': GOAL}}
                check.update(store.record(proof, check, step=i))
                path = f'workspace/{i}.lean'
                (root / path).write_text(proof)
                checks.append(event('write_file', {'path': path}, check, step=i))
            saved = checkpoint(CASE, store, checks, 2, 'handoff/test.json',
                               hotspots={'length_regions': {'candidate_id': 'candidate0', 'regions': []}})
            pending = saved['exploration_candidate']
            self.assertEqual(pending['candidate_id'], 'candidate2')
            self.assertFalse(pending['eligible_for_selection'])
            self.assertNotIn('proof', pending)
            self.assertNotIn('goal_at_first_error', pending)
            self.assertEqual(pending['line'], 2)
            self.assertEqual(pending['proof_path'], 'candidates/candidate2.lean')
            self.assertEqual(saved['main_length_regions']['candidate_id'], 'candidate0')
            self.assertNotIn('length_regions', saved['main_hotspots'])
            self.assertEqual(store.select_best()['candidate_id'], 'candidate0')
            # Overwriting a draft makes its old failure ineligible for automatic carry-over.
            (root / 'workspace/2.lean').write_text('by trivial')
            failures, _, _ = handoff_history(checks, 2)
            self.assertEqual(exploration_candidate(store, failures)['candidate_id'], 'candidate1')
            (root / 'workspace/1.lean').unlink()
            self.assertIsNone(exploration_candidate(store, failures))

    def test_later_success_supersedes_failed_check_of_same_text(self):
        with TemporaryDirectory() as temp:
            root = Path(temp); (root / 'workspace').mkdir()
            store = Candidates(root, 'by trivial', {'valid': True})
            proof = 'by exact True.intro'
            record = store.record(proof, {'valid': False}, step=1)
            (root / 'workspace/main.lean').write_text(proof)
            failures = [{'candidate_id': record['candidate_id'], 'step': 1}]
            store.record(proof, {'valid': True}, step=2)
            self.assertIsNone(exploration_candidate(store, failures))

    def test_large_failed_draft_is_only_a_small_pointer_to_error(self):
        with TemporaryDirectory() as temp:
            root = Path(temp); (root / 'workspace').mkdir()
            store = Candidates(root, 'by trivial', {'valid': True})
            proof = 'by\n' + '\n'.join(f'  have h{i} : True := by trivial' for i in range(400)) + '\n  exact missing'
            record = store.record(proof, {'valid': False}, step=1)
            (root / 'workspace/main.lean').write_text(proof)
            pending = exploration_candidate(store, [{'candidate_id': record['candidate_id'], 'step': 1, 'line': 402}])
            self.assertNotIn('proof', pending)
            self.assertNotIn('proof_excerpt', pending)
            self.assertEqual(pending['line'], 402)
            self.assertEqual((root / pending['proof_path']).read_text().strip(), proof.strip())
            self.assertLess(len(json.dumps(pending).encode()), 600)

    def test_context_pressure_removes_draft_text_before_its_evidence(self):
        with TemporaryDirectory() as temp:
            store = Candidates(Path(temp), 'by trivial', {'valid': True})
            saved = checkpoint(CASE, store, [], 1, 'handoff/test.json')
            saved['exploration_candidate'] = {'candidate_id': 'candidate1', 'proof': 'x' * 4000,
                                               'proof_path': 'candidates/candidate1.lean', 'first_error': 'bad',
                                               'eligible_for_selection': False}
            def bound(messages, specs):
                payload = json.loads(messages[1]['content'])
                return 100 if 'proof' in (payload.get('exploration_candidate') or {}) else 10
            with mock.patch('agent.context.input_token_bound', side_effect=bound), \
                 mock.patch('settings.CHECKPOINT_MAX_TOKENS', 50):
                messages, _, omitted = rebuilt_messages(saved, [], 'discovery')
            carried = json.loads(messages[1]['content'])['exploration_candidate']
            self.assertNotIn('proof', carried)
            self.assertEqual(carried['first_error'], 'bad')
            self.assertEqual(carried['proof_path'], 'candidates/candidate1.lean')
            self.assertIn('exploration_candidate_details', omitted)
            self.assertIn('proof', saved['exploration_candidate'])

    def test_compact_feedback_survives_dropping_large_alternative(self):
        with TemporaryDirectory() as temp:
            store = Candidates(Path(temp), 'by trivial', {'valid': True})
            saved = checkpoint(CASE, store, [], 1, 'handoff/test.json')
            saved['notes'] = {'content': 'Continue repairing candidate1.'}
            saved['other_directions'] = [{'proof': 'x' * settings.CHECKPOINT_MAX_TOKENS}]
            saved['main_length_regions'] = {'candidate_id': 'candidate0', 'regions': [
                {'line': 2, 'end_line': 4, 'source_tokens_estimate': 30,
                 'proof_share_pct_estimate': 25, 'preview': 'x' * 5000}]}
            saved['exploration_candidate'] = {'candidate_id': 'candidate1', 'proof_excerpt': 'x' * 5000,
                                               'proof_path': 'candidates/candidate1.lean', 'first_error': 'bad'}
            messages, bound, omitted = rebuilt_messages(saved, [], 'discovery')
            carried = json.loads(messages[1]['content'])
            self.assertLessEqual(bound, settings.CHECKPOINT_MAX_TOKENS)
            self.assertEqual(carried['other_directions'], [])
            self.assertIn('other_directions', omitted)
            self.assertEqual(carried['notes'], saved['notes'])
            self.assertEqual(carried['main_length_regions']['regions'], [
                {'line': 2, 'end_line': 4, 'source_tokens_estimate': 30, 'proof_share_pct_estimate': 25}])
            self.assertEqual(carried['exploration_candidate']['proof_path'], 'candidates/candidate1.lean')
            self.assertNotIn('proof_excerpt', carried['exploration_candidate'])
            self.assertNotIn('main_length_regions', omitted)
            self.assertNotIn('exploration_candidate', omitted)
            self.assertIn('proof_excerpt', saved['exploration_candidate'])

    def test_compact_feedback_can_be_dropped_before_notes_when_still_over_budget(self):
        with TemporaryDirectory() as temp:
            store = Candidates(Path(temp), 'by trivial', {'valid': True})
            saved = checkpoint(CASE, store, [], 1, 'handoff/test.json')
            saved['notes'] = {'content': 'Continue repairing candidate1.'}
            saved['main_length_regions'] = {'candidate_id': 'candidate0', 'regions': [
                {'line': 2, 'end_line': 4, 'source_tokens_estimate': 30, 'proof_share_pct_estimate': 25}]}
            saved['exploration_candidate'] = {'candidate_id': 'candidate1', 'first_error': 'bad ' * 60,
                                               'proof_path': 'candidates/candidate1.lean'}
            without_feedback = {**saved, 'main_length_regions': None, 'exploration_candidate': None}
            _, base_bound, _ = rebuilt_messages(without_feedback, [], 'discovery')
            # Leave room for omission labels, but not the short feedback. Use the real byte estimator.
            budget = base_bound + 128
            with mock.patch('settings.CHECKPOINT_MAX_TOKENS', budget):
                messages, bound, omitted = rebuilt_messages(saved, [], 'discovery')
            carried = json.loads(messages[1]['content'])
            self.assertLessEqual(bound, budget)
            self.assertIsNone(carried['main_length_regions'])
            self.assertIsNone(carried['exploration_candidate'])
            self.assertEqual(carried['notes'], saved['notes'])
            self.assertNotIn('notes', omitted)
            self.assertIsNotNone(saved['exploration_candidate'])

    def test_long_best_proof_remains_inline_above_soft_target(self):
        with TemporaryDirectory() as temp:
            store = Candidates(Path(temp), 'by trivial', {'valid': True})
            saved = checkpoint(CASE, store, [], 1, 'handoff/test.json')
            saved['main_candidate']['proof'] = '1| by\n2| -- ' + 'x' * 50000
            messages, bound, _ = rebuilt_messages(saved, [], 'discovery')
            self.assertGreater(bound, settings.CHECKPOINT_MAX_TOKENS)
            self.assertLess(bound, settings.MAX_INPUT_TOKENS)
            self.assertEqual(json.loads(messages[1]['content'])['main_candidate'], saved['main_candidate'])

    def test_best_proof_over_hard_limit_is_replaced_by_immutable_file_pointer(self):
        with TemporaryDirectory() as temp:
            proof = 'by\n  -- ' + 'x' * settings.MAX_INPUT_TOKENS + '\n  trivial'
            store = Candidates(Path(temp), proof, {'valid': True})
            saved = checkpoint(CASE, store, [], 1, 'handoff/test.json')
            messages, bound, omitted = rebuilt_messages(saved, [], 'discovery')
            main = json.loads(messages[1]['content'])['main_candidate']
            self.assertLess(bound, settings.MAX_INPUT_TOKENS)
            self.assertNotIn('proof', main)
            self.assertIn('proof_omitted', main)
            self.assertIn('main_candidate.proof', omitted)
            self.assertEqual((Path(temp) / main['proof_path']).read_text().strip(), proof.strip())
            self.assertIn('proof', saved['main_candidate'])


if __name__ == '__main__':
    unittest.main()
