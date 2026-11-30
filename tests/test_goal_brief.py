# File: regression checks for goal-first model feedback and lossless saved states.
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from agent.tool_output import goal_brief, prepare_result, model_view
from agent.tools.lean_inspect_tool import line_brief
from agent.tools.lean_compile_tool import LeanCompileTool
from agent.tools.lean_try_tool import attempt_brief


class GoalBriefTest(unittest.TestCase):
    def test_long_context_keeps_target_in_all_three_surfaces(self):
        state = '\n'.join(f'h{i} : Nat' for i in range(300)) + '\n⊢ important_target = 42'
        tactic = {'pos': {'line': 2, 'column': 2}, 'endPos': {'line': 2, 'column': 20},
                  'tactic': 'exact missing', 'goals': state, 'tactic_index': 0}
        compiler = LeanCompileTool({'statement': 'theorem t : True'}, SimpleNamespace())
        compiler.elaborate = lambda proof: {'tactics': [tactic]}
        attempt = {'tactic': 'skip', 'ok': True, 'goals_closed': False, 'goals': [state],
                   'errors': [], 'messages': [], 'backend_error': False}
        summaries = [line_brief([tactic], 2)['tactics'][0]['goals'],
                     compiler.goal_at('by exact missing', {'line': 2, 'column': 10})['goals'],
                     attempt_brief(attempt)['goals']]
        for summary in summaries:
            self.assertEqual(summary['goals'][0]['target'], '⊢ important_target = 42')
            self.assertGreater(summary['goals'][0]['omitted_context_lines'], 0)
        with TemporaryDirectory() as temp:
            result = prepare_result({'ok': True, 'tactics': [tactic], 'brief': {'goals': summaries[0]}},
                                    Path(temp), 'inspect', exchanges=[])
            saved = (Path(temp) / result['output_path']).read_text()
            self.assertIn('h0 : Nat', saved)
            self.assertIn('h299 : Nat', saved)
            self.assertIn('important_target', json.dumps(model_view('lean_inspect', result)))

    def test_multigoal_counts_and_case_names(self):
        state = '\n\n'.join(f'case branch{i}\nh : True\n⊢ goal{i}' for i in range(6))
        summary = goal_brief(state)
        self.assertEqual((summary['goal_count'], summary['omitted_goals']), (6, 2))
        self.assertEqual([g['target'] for g in summary['goals']], [f'⊢ goal{i}' for i in range(4)])
        self.assertEqual(summary['goals'][0]['case'], 'case branch0')

    def test_empty_opaque_and_multiline_targets(self):
        self.assertEqual(goal_brief([])['goal_count'], 0)
        self.assertEqual(goal_brief('no goals')['goal_count'], 0)
        opaque = goal_brief('unexpected REPL state')
        self.assertIsNone(opaque['goal_count'])
        self.assertIn('unexpected', opaque['unparsed'])
        self.assertEqual(goal_brief('h : True\n⊢ ∀ n : Nat,\n  n = n')['goals'][0]['target'], '⊢ ∀ n : Nat,\n  n = n')

    def test_large_targets_are_bounded_and_marked(self):
        summary = goal_brief(['h : True\n⊢ ' + 'True ∧ ' * 1000] * 6)
        self.assertLess(len(json.dumps(summary, ensure_ascii=False)), 1800)
        self.assertTrue(all('truncated' in g['target'] for g in summary['goals']))


if __name__ == '__main__':
    unittest.main()
