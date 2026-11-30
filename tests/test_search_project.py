# File: search_project: namespace-qualified declarations from the pinned project, usable in context.
# Uses the local Lean 4.26 REPL checkout (skipped where it does not exist).

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from agent.lean.repl import PersistentLeanRepl, ReplError
from agent.tools import LeanCompileTool, SearchProjectTool


SOURCE = '''/-! Module notes: theorem fake_in_comment : True -/
namespace Foo
/-- A docstring that mentions
theorem NotReal : True := trivial
-/
theorem bar : True := trivial
namespace Inner
@[simp] lemma baz (n : Nat) : n = n := rfl
end Inner
private theorem hidden : True := trivial
theorem _root_.Top.level : True := trivial
noncomputable section
def Quux.thing : Nat := 0
end
end Foo
theorem target_thm : True := trivial
'''


class FakeRepl:
    def __init__(self, known):
        self.known, self.checked = known, []

    def ensure_base(self):
        return 0

    def send(self, request):
        name = request["cmd"].removeprefix("#check @")
        self.checked.append(name)
        return {"messages": [{"severity": "info", "data": f"{name} (n : Nat) : n = n"}] if name in self.known
                else [{"severity": "error", "data": f"unknown {name}"}]}


class SearchProjectTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "Proj").mkdir()
        (self.root / "Proj/A.lean").write_text(SOURCE)
        dependency = self.root / ".lake/packages/dep"
        dependency.mkdir(parents=True)
        (dependency / "Dep.lean").write_text("namespace Dep\ntheorem bar_dep : True := trivial\nend Dep\n")
        self.repl = FakeRepl({"Foo.bar", "Foo.Inner.baz"})
        self.tool = SearchProjectTool(SimpleNamespace(case={"name": "target_thm"}, repl=self.repl), root=self.root)

    def tearDown(self):
        self.temp.cleanup()

    def names(self, query, **options):
        return [result["name"] for result in self.tool.run(query, **options)["results"]]

    def test_index_tracks_namespaces_and_skips_comments(self):
        names = {entry["name"] for entry in self.tool.entries("project")}
        self.assertEqual(names, {"Foo.bar", "Foo.Inner.baz", "Foo.hidden", "Top.level", "Foo.Quux.thing", "target_thm"})
        self.assertEqual({entry["name"] for entry in self.tool.entries("dependencies")}, {"Dep.bar_dep"})

    def test_scope_ranking_and_usable_here(self):
        self.assertEqual(self.names("bar"), ["Foo.bar"])
        self.assertEqual(self.names("bar", scope="all"), ["Foo.bar"])
        self.assertEqual(self.tool.run("bar", scope="all")["unavailable_count"], 1)
        result = self.tool.run("baz")["results"][0]
        self.assertEqual((result["name"], result["file"], result["usable_here"]), ("Foo.Inner.baz", "Proj/A.lean:8", True))
        self.assertEqual("Foo.Inner.baz (n : Nat) : n = n", result["statement"])
        self.assertEqual(self.tool.run("level")["results"], [])

    def test_unavailable_private_names_are_checked_and_the_target_is_hidden(self):
        hidden = self.tool.run("hidden")
        self.assertEqual(hidden["results"], [])
        self.assertEqual(hidden["unavailable_count"], 1)
        self.assertIn("Foo.hidden", self.repl.checked)
        self.assertEqual(self.tool.run("target_thm")["match_count"], 0)

    def test_private_names_available_in_context_are_returned_and_cached(self):
        self.repl.known.add("Foo.hidden")
        result = self.tool.run("hidden")
        self.assertEqual([row["name"] for row in result["results"]], ["Foo.hidden"])
        self.assertTrue(result["results"][0]["usable_here"])
        self.assertEqual(result["unavailable_count"], 0)
        self.assertEqual(self.tool.run("hidden"), result)
        self.assertEqual(self.repl.checked.count("Foo.hidden"), 1)

    def test_statement_fragments_match_and_limits_apply(self):
        self.assertEqual(self.names("n = n"), ["Foo.Inner.baz"])
        self.assertEqual(len(self.tool.run("Foo", max_results=2)["results"]), 2)
        for bad in ({"query": "x"}, {"query": "bar", "scope": "versions"}):
            self.assertFalse(self.tool.run(**bad)["ok"])
        clamped = self.tool.run("Foo", max_results=21)   # out of range: clamped to 10, not an error
        self.assertTrue(clamped["ok"])
        self.assertLessEqual(len(clamped["results"]), 10)


    def test_filtering_precedes_limit_and_checks_are_cached(self):
        (self.root / "Proj/B.lean").write_text("\n".join(
            f"theorem find_{i:02d} : True := trivial" for i in range(12)))
        self.repl.known.update(f"find_{i:02d}" for i in range(6, 12))
        result = self.tool.run("find_", max_results=5)
        self.assertEqual([r["name"] for r in result["results"]], [f"find_{i:02d}" for i in range(6, 11)])
        self.assertEqual((result["examined_count"], result["unavailable_count"], result["unexamined_count"]), (11, 6, 1))
        checked = list(self.repl.checked)
        self.assertEqual(self.tool.run("find_", max_results=5), result)
        self.assertEqual(self.repl.checked, checked)

    def test_scan_budget_does_not_claim_no_usable_matches_exist(self):
        (self.root / "Proj/B.lean").write_text("\n".join(
            f"theorem find_{i:02d} : True := trivial" for i in range(30)))
        self.repl.known.add("find_29")
        result = self.tool.run("find_")
        self.assertEqual(result["results"], [])
        self.assertEqual((result["examined_count"], result["unexamined_count"]), (25, 5))
        self.assertEqual(len(self.repl.checked), 25)

    def test_transport_failure_is_explicit_and_not_cached_as_missing(self):
        original = self.repl.send
        def fail(request):
            raise ReplError("connection lost")
        self.repl.send = fail
        failed = self.tool.run("bar")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["unexamined_count"], 1)
        self.assertNotIn("Foo.bar", self.tool.checked_names)
        self.repl.send = original
        self.assertEqual(self.names("bar"), ["Foo.bar"])

    def test_long_checked_type_is_explicitly_truncated(self):
        self.repl.send = lambda request: {"messages": [{"severity": "info", "data": "Foo.bar : " + "Nat → " * 1000}]}
        result = self.tool.run("bar")["results"][0]
        self.assertTrue(result["type_truncated"])
        self.assertIn("use lean_inspect_name", result["statement"])
        self.assertLess(len(result["statement"]), 900)

PROJECT = Path("/Users/kezhang/Desktop/projects/ai4verficoding/environments/repl/4.26")
BINARY = PROJECT / ".lake/build/bin/repl"


@unittest.skipUnless(BINARY.is_file() and shutil.which("lake"), "Requires the local Lean 4.26 REPL")
class SearchProjectLeanTest(unittest.TestCase):
    def test_same_file_private_is_usable_but_out_of_context_private_is_not(self):
        context = "import Lean\nnamespace Local\nprivate theorem helper : True := trivial\n"
        with TemporaryDirectory() as temp, PersistentLeanRepl(
                PROJECT, ["lake", "env", str(BINARY)], context, timeout=15, startup_timeout=30) as repl:
            root = Path(temp)
            (root / "Local.lean").write_text(context + "theorem searchTest : True := by trivial\nend Local\n")
            (root / "Foreign.lean").write_text(
                "namespace Foreign\nprivate theorem helper : True := trivial\nend Foreign\n")
            case = {"name": "Local.searchTest", "statement": "theorem searchTest : True",
                    "context": context, "reference_proof": "by exact helper"}
            compiler = LeanCompileTool(case, repl)
            self.assertTrue(compiler.run(proof="by exact helper")["valid"])
            tool = SearchProjectTool(compiler, root=root)
            result = tool.run("helper")
            self.assertTrue(result["ok"])
            self.assertEqual([row["name"] for row in result["results"]], ["Local.helper"])
            self.assertEqual(result["unavailable_count"], 1)
            self.assertEqual(tool.run("searchTest")["match_count"], 0)

    def test_usable_here_is_a_real_check_in_the_question_context(self):
        with TemporaryDirectory() as temp, PersistentLeanRepl(PROJECT, ["lake", "env", str(BINARY)], "import Lean",
                                                               timeout=15, startup_timeout=30) as repl:
            root = Path(temp)
            (root / "Copy.lean").write_text("protected theorem Nat.add_comm : True := trivial\n"
                                            "theorem Foo.unknownThing : True := trivial\n")
            case = {"name": "searchTest", "statement": "theorem searchTest : True", "reference_proof": "by trivial"}
            tool = SearchProjectTool(LeanCompileTool(case, repl), root=root)
            self.assertTrue(tool.run("add_comm")["results"][0]["usable_here"])
            self.assertEqual(tool.run("unknownThing")["results"], [])


if __name__ == "__main__":
    unittest.main()
