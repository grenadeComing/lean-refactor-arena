# File: tests of the environment preparation: preparation/environments.select_environment (a problem that does not list
# its source's main version runs in a listed version with a REPL) and preparation/build.py (plan, clone, compile,
# a failing file only affects its own problems, a patch release without a REPL tag).

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preparation.environments import select_environment  # noqa: E402
import preparation.build as prepare  # noqa: E402

MAIN = {"path": "projects/cslib", "lean_version": "v4.31.0", "revision": "a" * 40,
        "repository": "https://github.com/leanprover/cslib.git", "mathlib_cache": True}


def config():
    return {"projects": {"cslib": dict(MAIN)}, "repls": {"v4.31.0": {"path": "repl/4.31", "revision": "r" * 40}}}


def row(name, *versions, source="cslib", file_path="Cslib/Foo.lean", url=""):
    return {"name": name, "source": source, "file_path": file_path, "url": url,
            "version_info": [{v: rev} for v, rev in versions]}


class SelectEnvironmentTest(unittest.TestCase):
    def test_configured_project_when_listed(self):
        chosen = select_environment(row("p", ("v4.33.0", "b" * 40), ("v4.31.0", "a" * 40)), Path("/env"), config(),
                                    check_ready=False)
        self.assertEqual((chosen["lean_version"], chosen["project_root"]), ("v4.31.0", "/env/projects/cslib"))

    def test_first_listed_version_with_a_repl_otherwise(self):
        cfg = config()
        cfg["repls"]["v4.33.0"] = {"path": "repl/4.33", "revision": "s" * 40}
        cfg["version_projects"] = {"cslib": {"v4.33.0": "/fast/cslib/v4.33.0"}}
        chosen = select_environment(row("p", ("v4.32.0", "c" * 40), ("v4.33.0", "b" * 40)), Path("/env"), cfg,
                                    check_ready=False)
        self.assertEqual((chosen["lean_version"], chosen["project_revision"]), ("v4.33.0", "b" * 40))
        self.assertEqual(chosen["project_root"], "/fast/cslib/v4.33.0")
        self.assertTrue(chosen["repl_root"].endswith("repl/4.33"))

    def test_no_listed_version_with_a_repl(self):
        with self.assertRaisesRegex(ValueError, "build.py"):
            select_environment(row("p", ("v4.33.0", "b" * 40)), Path("/env"), config(), check_ready=False)


class PlanTest(unittest.TestCase):
    def test_pairs_modules_and_repls(self):
        rows = [row("one", ("v4.31.0", "a" * 40), ("v4.30.0", "d" * 40)),
                row("two", ("v4.31.0", "a" * 40), file_path="Cslib/Bar.lean"),
                row("three", ("v4.33.0", "b" * 40), file_path="Cslib/Baz.lean")]
        repls, pairs = prepare.plan(rows, Path("/env"), config())
        by_version = {p["version"]: p for p in pairs}
        self.assertEqual(by_version["v4.31.0"]["modules"], {"Cslib.Foo", "Cslib.Bar"})
        self.assertEqual(by_version["v4.31.0"]["path"], Path("/env/projects/cslib"))
        self.assertEqual(by_version["v4.30.0"]["path"], Path("/env/versions/cslib/v4.30.0"))
        self.assertEqual(repls, ["v4.33.0"])  # "three" runs in v4.33.0, which has no REPL yet.

    def test_a_new_source_gets_a_project_and_a_repl(self):
        cfg = config()
        rows = [row("lp1", ("v4.35.0-rc3", "e" * 40), source="leanpool", file_path="LeanPool/X.lean",
                    url="https://github.com/Vilin97/lean-pool"),
                row("lp2", ("v4.35.0-rc3", "e" * 40), source="leanpool", file_path="LeanPool/Y.lean")]
        prepare.add_new_sources(rows, Path("/env"), cfg)
        self.assertEqual(cfg["projects"]["leanpool"], {"path": "versions/leanpool/v4.35.0-rc3",
                                                       "lean_version": "v4.35.0-rc3", "revision": "e" * 40,
                                                       "repository": "https://github.com/Vilin97/lean-pool"})
        repls, pairs = prepare.plan(rows, Path("/env"), cfg)
        self.assertEqual(repls, ["v4.35.0-rc3"])
        self.assertEqual(pairs[0]["modules"], {"LeanPool.X", "LeanPool.Y"})
        self.assertEqual(pairs[0]["path"], Path("/env/versions/leanpool/v4.35.0-rc3"))

    def test_a_new_source_without_a_url(self):
        with self.assertRaisesRegex(ValueError, "url"):
            prepare.add_new_sources([row("x", ("v4.35.0", "e" * 40), source="new")], Path("/env"), config())


def git(root, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


class CloneTest(unittest.TestCase):
    def test_clone_by_tag_and_an_interrupted_clone_leaves_nothing(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            (source / "lean-toolchain").write_text("leanprover/lean4:v4.31.0\n")
            git(source, "init", "-q")
            git(source, "add", ".")
            git(source, "commit", "-qm", "x")
            git(source, "tag", "v4.31.0")
            target, log = Path(temp) / "repl" / "v4.31.0", Path(temp) / "log.txt"
            prepare.clone(str(source), "v4.31.0", target, log)
            self.assertEqual(prepare.toolchain(target), "v4.31.0")
            self.assertFalse(target.with_name("v4.31.0.partial").exists())
            missing = Path(temp) / "repl" / "v9"
            with mock.patch.object(prepare.time, "sleep") as sleep, self.assertRaises(RuntimeError):
                prepare.clone(str(source), "no-such-tag", missing, log)
            self.assertEqual(sleep.call_count, prepare.NETWORK_ATTEMPTS - 1)  # The fetch was retried.
            self.assertFalse(missing.exists())


class BuildReplTest(unittest.TestCase):
    """A local stand-in for the REPL repository with only the tag v4.34.0; `lake build` is recorded, not run."""

    def build(self, version):
        temp = Path(self.enterContext(TemporaryDirectory())).resolve()   # build.py gets a resolved base
        source = temp / "repl-source"
        source.mkdir()
        (source / "lean-toolchain").write_text("leanprover/lean4:v4.34.0\n")
        git(source, "init", "-q")
        git(source, "add", ".")
        git(source, "commit", "-qm", "x")
        git(source, "tag", "v4.34.0")
        real_run, lake = prepare.run, []

        # this is for: running git for real and recording lake.
        def run(command, cwd, log_path, attempts=1):
            if command[0] == "lake":
                lake.append((command, cwd))
            else:
                real_run(command, cwd, log_path, attempts)
        self.enterContext(mock.patch.object(prepare, "REPL_REPOSITORY", str(source)))
        self.enterContext(mock.patch.object(prepare, "run", run))
        self.enterContext(mock.patch.object(prepare.time, "sleep"))
        cfg = {"projects": {}, "repls": {}}
        prepare.build_repl(version, temp / "envs", cfg, temp / "logs")
        return cfg, lake, temp / "envs" / "repl" / version, git(source, "rev-parse", "HEAD")

    def test_untagged_patch_release_builds_the_minor_release_source_with_its_toolchain(self):
        cfg, lake, root, head = self.build("v4.34.1")
        self.assertEqual(prepare.toolchain(root), "v4.34.1")
        self.assertEqual(cfg["repls"]["v4.34.1"], {"path": "repl/v4.34.1", "revision": head})
        self.assertEqual(lake, [(["lake", "build", "repl"], root.resolve())])

    def test_other_missing_tags_still_fail(self):
        for version in ("v4.36.0", "v4.35.1-rc1", "v4.33.1"):
            with self.subTest(version=version), self.assertRaises(RuntimeError):
                self.build(version)


class PrepareRunTest(unittest.TestCase):
    """A full run against a local checkout with a fake `lake` that records its arguments; building the module
    Cslib.Bad fails."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        base = self.base = Path(self.temp.name)
        project = base / "projects/cslib"
        (project / "Cslib").mkdir(parents=True)
        (project / "lean-toolchain").write_text("leanprover/lean4:v4.31.0\n")
        (project / "lake-manifest.json").write_text(json.dumps({"name": "cslib", "packages": [{"name": "mathlib"}]}))
        for name in ("Foo", "Bad"):
            (project / f"Cslib/{name}.lean").write_text("theorem foo : True := by trivial\n")
        git(project, "init", "-q")
        git(project, "add", ".")
        git(project, "commit", "-qm", "x")
        self.revision = git(project, "rev-parse", "HEAD")
        cfg = config()
        cfg["projects"]["cslib"]["revision"] = self.revision
        self.config_path = base / "config.json"
        self.config_path.write_text(json.dumps(cfg))
        self.input = base / "problems.jsonl"
        self.write_problems(row("foo", ("v4.31.0", self.revision)),
                            row("bad", ("v4.31.0", self.revision), file_path="Cslib/Bad.lean"),
                            row("gone", ("v4.31.0", self.revision), file_path="Cslib/Missing.lean"))
        fake = base / "bin"
        fake.mkdir()
        self.calls = base / "lake_calls.txt"
        (fake / "lake").write_text(f'#!/bin/sh\necho "$@" >> {self.calls}\ncase "$*" in *Bad*) exit 1;; esac\n')
        (fake / "lake").chmod(0o755)
        self.env = mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def write_problems(self, *rows):
        self.input.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    def main(self, *extra):
        argv = ["prepare.py", "--input", str(self.input), "--config", str(self.config_path), *extra]
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            return prepare.main()

    def report(self):
        return json.loads(next((self.base / "logs").glob("prepare_*.json")).read_text())

    def test_one_failing_module_only_affects_its_own_problem(self):
        before = self.config_path.read_text()
        self.assertEqual(self.main(), 1)
        self.assertEqual(self.calls.read_text().splitlines(),
                         ["exe cache get", "build +Cslib.Bad +Cslib.Foo", "build +Cslib.Bad", "build +Cslib.Foo"])
        problems = self.report()["problems"]
        self.assertTrue(problems["foo"]["ready"])
        self.assertIn("failed", problems["bad"]["error"])
        self.assertEqual(problems["gone"]["error"], "file not in this checkout")
        self.assertEqual(self.config_path.read_text(), before)  # Nothing new to record.

    def test_compiled_mathlib_is_not_downloaded_again(self):
        olean = self.base / "projects/cslib/.lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean"
        olean.parent.mkdir(parents=True)
        olean.write_text("")
        self.write_problems(row("foo", ("v4.31.0", self.revision)))
        self.assertEqual(self.main(), 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["build +Cslib.Foo"])

    def test_plan_builds_nothing(self):
        self.assertEqual(self.main("--plan"), 0)
        self.assertFalse(self.calls.exists())

    def test_a_checkout_at_another_revision_is_not_touched(self):
        cfg = json.loads(self.config_path.read_text())
        cfg["projects"]["cslib"]["revision"] = "f" * 40
        self.config_path.write_text(json.dumps(cfg))
        self.write_problems(row("foo", ("v4.31.0", "f" * 40)))
        self.assertEqual(self.main(), 1)
        environment = self.report()["environments"][0]
        self.assertEqual(environment["status"], "failed")
        self.assertIn("is at", environment["error"])
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
