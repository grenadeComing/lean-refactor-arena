# File: which Lean environment (project checkout + REPL) each problem uses, read from the environments config.
# The config (written by preparation/restore.py, extended by preparation/build.py) maps
#   projects[source]          -> the source's main project: path, Lean version, git revision, repository
#   repls[lean_version]       -> a built Lean REPL for that version
#   version_projects[source]  -> checkouts of the other Lean versions (used only for the zero-shot version checks)

import json
from pathlib import Path
import subprocess


# this is for: loading the environments config; paths inside it are relative to the config's directory.
def read_environments(path):
    path = Path(path).resolve()
    return path.parent, json.loads(path.read_text())


# this is for: reading the git commit a checkout is at (to verify it is the revision the problem lists).
def git_revision(root):
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.PIPE).strip()


# this is for: finding the checkout of one (source, Lean version) pair. The source's main project if that is the
# pair, else the config's version_projects entry, else the default place versions/<source>/<version>.
def version_root(problem, version, revision, base, config):
    project = config.get("projects", {}).get(problem.get("source"), {})
    if (project.get("lean_version"), project.get("revision")) == (version, revision):
        return (base / project["path"]).resolve()
    override = config.get("version_projects", {}).get(problem.get("source"), {}).get(version)
    return (base / (override or f"versions/{problem['source']}/{version}")).resolve()


# this is for: choosing the environment a problem runs in. Its source's main project when the problem lists that
# version and revision; otherwise the first version the problem lists that has a REPL. With check_ready it also
# verifies that the checkout and the REPL exist at the right versions (a mismatch would give wrong scores).
def select_environment(problem, base, config, check_ready=True):
    project = config["projects"][problem["source"]]
    version, revision = project["lean_version"], project["revision"]
    listed = {v: rev for entry in problem["version_info"] for v, rev in entry.items()}
    if listed.get(version) == revision:
        root = (base / project["path"]).resolve()
    else:
        version = next((v for v in listed if v in config["repls"]), None)
        if version is None:
            raise ValueError(f"{problem['name']}: none of its Lean versions has a REPL; run preparation/build.py")
        revision = listed[version]
        root = version_root(problem, version, revision, base, config)
    repl = config["repls"][version]
    repl_root = (base / repl["path"]).resolve()
    binary = repl_root / ".lake/build/bin/repl"
    if check_ready:
        for path, expected in ((root, revision), (repl_root, repl["revision"])):
            if not path.is_dir():
                raise FileNotFoundError(f"Environment missing: {path}; run preparation/build.py")
            if (path / "lean-toolchain").read_text().strip() != f"leanprover/lean4:{version}" or git_revision(path) != expected:
                raise ValueError(f"Version/revision mismatch in {path}")
        if not binary.is_file():
            raise FileNotFoundError(f"REPL is not built: {binary}")
    return {"source": problem["source"], "lean_version": version, "project_revision": revision,
            "repl_revision": repl["revision"], "project_root": str(root), "repl_root": str(repl_root),
            "repl_bin": str(binary)}
