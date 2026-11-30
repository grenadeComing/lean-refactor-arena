# File: compiles the Lean environments a problem list needs, on top of what preparation/restore.py downloaded.
# Usage: python preparation/build.py --input PROBLEMS.jsonl --config ENVS/config.json [--plan]
# For every (source, Lean version, revision) the problems list, it
#   1. reuses the checkout, or clones it (into a temporary directory, renamed only when complete),
#   2. downloads Mathlib's compiled cache if Mathlib is not compiled there yet,
#   3. compiles the files the problems are in (`lake build +Module`; up-to-date files take seconds),
# builds a Lean REPL for each version a problem runs in that has none, adds new sources (e.g. LeanPool) from the
# problems' url, and records new REPLs/sources in the config. Running it again only redoes what is missing.
# Network steps are tried 3 times. Use local disk: on GPFS compiling takes hours.

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preparation.environments import git_revision, select_environment, version_root  # noqa: E402

REPL_REPOSITORY = "https://github.com/leanprover-community/repl.git"
NETWORK_ATTEMPTS = 3


# this is for: running one shell command with its output appended to a log file; network commands get retries.
def run(command, cwd, log_path, attempts=1):
    """Run a command, appending its output to log_path; raise with the log's tail if every attempt fails."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, attempts + 1):
        with log_path.open("a") as log:
            log.write(f"\n$ {' '.join(command)}  (in {cwd}, attempt {attempt})\n")
            log.flush()
            code = subprocess.run(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT).returncode
        if code == 0:
            return
        if attempt < attempts:
            time.sleep(10 * attempt)
    tail = "\n".join(log_path.read_text().splitlines()[-15:])
    raise RuntimeError(f"`{' '.join(command[:4])}` failed (exit {code}); log: {log_path}\n{tail}")


# this is for: downloading one git revision or tag. It goes to <dir>.partial first and is renamed only when
# complete, so an interrupted download never leaves a half checkout that later runs would trust.
def clone(repository, ref, root, log_path):
    """Check out `ref` (a commit or a tag) at root. A temporary directory becomes root only when complete, so an
    interrupted clone never leaves a half checkout behind."""
    partial = root.with_name(root.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    run(["git", "init", "-q"], partial, log_path)
    run(["git", "remote", "add", "origin", repository], partial, log_path)
    run(["git", "fetch", "-q", "--depth", "1", "origin", ref], partial, log_path, attempts=NETWORK_ATTEMPTS)
    run(["git", "checkout", "-q", "--detach", "FETCH_HEAD"], partial, log_path)
    if root.exists():
        root.rmdir()  # An empty directory (checkout_state calls it missing); anything else raises.
    partial.rename(root)


# this is for: reading which Lean version a checkout uses (its lean-toolchain file).
def toolchain(root):
    return (root / "lean-toolchain").read_text().strip().split(":")[-1]


# this is for: deciding whether a checkout can be reused ('present'), must be downloaded ('missing'), or is
# something else that must not be touched (returns the reason).
def checkout_state(root, revision, version):
    """'present' (this revision and Lean version), 'missing' (nothing there), or why the directory is unusable."""
    if not root.exists() or (root.is_dir() and not any(root.iterdir())):
        return "missing"
    try:
        found = git_revision(root)
    except (OSError, subprocess.SubprocessError):
        return f"{root} exists but is not a git checkout"
    if found != revision:
        return f"{root} is at {found[:12]}, the problems list {revision[:12]}"
    if toolchain(root) != version:
        return f"{root} uses Lean {toolchain(root)}, the problems list {version}"
    return "present"


# this is for: finding where compiled Mathlib should be for this project (None if it does not use Mathlib),
# so the Mathlib cache is downloaded only when it is missing.
def mathlib_olean(root):
    """Where compiled Mathlib lives for a project that is Mathlib or depends on it; None for other projects."""
    manifest = root / "lake-manifest.json"
    data = json.loads(manifest.read_text()) if manifest.exists() else {}
    if data.get("name") == "mathlib":
        return root / ".lake/build/lib/lean/Mathlib.olean"
    if any(package.get("name") == "mathlib" for package in data.get("packages", [])):
        return root / ".lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean"
    return None


# this is for: turning a problem's file path (Cslib/Foo.lean) into the Lean module name (Cslib.Foo).
def module(row):
    return row["file_path"].removesuffix(".lean").replace("/", ".") if row.get("file_path") else None


# this is for: a source the config does not know yet (e.g. LeanPool): its main project becomes the version most
# of its problems list, downloaded from the problems' url.
def add_new_sources(rows, base, config):
    """A source without a configured project gets the pair most of its problems list, cloned under versions/."""
    for source in sorted({row["source"] for row in rows} - set(config["projects"])):
        own = [row for row in rows if row["source"] == source]
        pairs = Counter((v, rev) for row in own for entry in row["version_info"] for v, rev in entry.items())
        (version, revision), _ = pairs.most_common(1)[0]
        url = next((row["url"] for row in own if row.get("url")), None)
        if not url:
            raise ValueError(f"New source {source}: its problems give no repository url; add it to the config")
        config["projects"][source] = {"path": f"versions/{source}/{version}", "lean_version": version,
                                      "revision": revision, "repository": url}


# this is for: the Lean version a problem will run in (the same rule as preparation/environments.select_environment),
# so we know which versions need a REPL.
def run_version(row, config):
    """The Lean version the problem runs in: as select_environment picks it, or the first listed if none has a REPL."""
    project = config["projects"][row["source"]]
    listed = {v: rev for entry in row["version_info"] for v, rev in entry.items()}
    if listed.get(project["lean_version"]) == project["revision"]:
        return project["lean_version"]
    return next((v for v in listed if v in config["repls"]), next(iter(listed)))


# this is for: listing what to prepare: REPL versions to build, and every (source, version, revision) the problems
# list, with its checkout path and the modules to compile.
def plan(rows, base, config):
    """REPL versions to build, and the (source, version, revision) pairs with their path, repository and modules."""
    repls = sorted({run_version(row, config) for row in rows} - set(config["repls"]))
    pairs = {}
    for row in rows:
        for entry in row["version_info"]:
            version, revision = next(iter(entry.items()))
            pair = pairs.setdefault((row["source"], version, revision), {
                "source": row["source"], "version": version, "revision": revision,
                "path": version_root(row, version, revision, base, config),
                "repository": config["projects"][row["source"]].get("repository") or row.get("url"),
                "modules": set(), "problems": []})
            pair["problems"].append(row["name"])
            if module(row):
                pair["modules"].add(module(row))
    return repls, list(pairs.values())


# this is for: downloading and building the Lean REPL for one Lean version (repl tag = version) and recording it.
def build_repl(version, base, config, logs):
    """The REPL for one Lean version, recorded in the config."""
    root = (base / "repl" / version).resolve()
    log_path = logs / f"repl_{version}.log"
    if not root.exists() or not any(root.iterdir()):
        try:
            clone(REPL_REPOSITORY, version, root, log_path)
        except RuntimeError:
            # The REPL repository has no tag for some patch releases (the final lists v4.33.1 and v4.34.1): build the
            # same minor version's .0 source with this version's toolchain.
            patch = re.fullmatch(r"(v\d+\.\d+)\.[1-9]\d*", version)
            if patch is None:
                raise
            clone(REPL_REPOSITORY, patch[1] + ".0", root, log_path)
            (root / "lean-toolchain").write_text(f"leanprover/lean4:{version}\n")
    if toolchain(root) != version:
        raise ValueError(f"REPL tag {version} uses Lean {toolchain(root)}")
    run(["lake", "build", "repl"], root, log_path)
    config["repls"][version] = {"path": str(root.relative_to(base)), "revision": git_revision(root)}


# this is for: preparing one (source, version, revision): checkout, Mathlib cache, compile the problems' files.
# If compiling all files at once fails, files are compiled one by one so one bad file only affects its own problems.
def prepare_pair(pair, logs):
    """Checkout, Mathlib cache and modules of one pair. Returns its report entry; failed_modules lists the modules
    that did not compile (their problems are not ready), error a failure of the whole pair."""
    started = time.monotonic()
    root, log_path = pair["path"], logs / f"{pair['source']}_{pair['version']}.log"
    entry = {key: pair[key] for key in ("source", "version", "revision")}
    entry.update(path=str(root), modules=sorted(pair["modules"]), log=str(log_path))
    try:
        state = checkout_state(root, pair["revision"], pair["version"])
        if state == "missing":
            clone(pair["repository"], pair["revision"], root, log_path)
            state = checkout_state(root, pair["revision"], pair["version"])
        if state != "present":
            raise ValueError(state)
        olean = mathlib_olean(root)
        if olean is not None and not olean.exists():
            run(["lake", "exe", "cache", "get"], root, log_path, attempts=NETWORK_ATTEMPTS)
        failed = {m: "file not in this checkout" for m in pair["modules"]
                  if not (root / (m.replace(".", "/") + ".lean")).exists()}
        modules = sorted(pair["modules"] - set(failed))
        try:
            if modules:
                run(["lake", "build", *["+" + m for m in modules]], root, log_path)
        except RuntimeError:
            for m in modules:  # Find the modules that fail; the others still get built.
                try:
                    run(["lake", "build", "+" + m], root, log_path)
                except RuntimeError as error:
                    failed[m] = str(error).splitlines()[0]
        entry.update(status="ready" if not failed else "some_modules_failed", failed_modules=failed)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        entry.update(status="failed", error=str(error))
    entry["seconds"] = round(time.monotonic() - started, 1)
    return entry


# this is for: telling, per problem, whether it can run now (its REPL, checkout and file are ready) and if not why.
def problem_status(rows, base, config, entries, repl_errors):
    """Whether each problem can run: its environment's REPL, checkout and module are ready."""
    by_pair = {(e["source"], e["version"], e["revision"]): e for e in entries}
    status = {}
    for row in rows:
        try:
            chosen = select_environment(row, base, config, check_ready=False)
        except (KeyError, ValueError) as error:
            status[row["name"]] = {"ready": False, "error": str(error)}
            continue
        version = chosen["lean_version"]
        entry = by_pair.get((row["source"], version, chosen["project_revision"]), {})
        error = (repl_errors.get(version) or entry.get("error")
                 or entry.get("failed_modules", {}).get(module(row)))
        if not entry:
            error = error or "its environment was not prepared"
        status[row["name"]] = {"ready": not error, "lean_version": version, **({"error": error} if error else {})}
    return status


# this is for: the command line: plan, print the plan, build REPLs and environments, save config and report.
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, required=True, help="Problems in the Arena JSONL format")
    parser.add_argument("--config", type=Path,
                        default=Path(os.environ.get("ENVIRONMENTS_CONFIG", Path(__file__).with_name("config.json"))))
    parser.add_argument("--plan", action="store_true", help="Print what would be done; no downloads or builds")
    args = parser.parse_args()
    config_path = args.config.resolve()
    base = config_path.parent
    original = json.loads(config_path.read_text())
    config = json.loads(config_path.read_text())
    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line.strip()]

    # 1. Plan.
    add_new_sources(rows, base, config)
    repls, pairs = plan(rows, base, config)
    print(f"{len(rows)} problems; {len(pairs)} (source, version) environments; REPLs to build: {repls or 'none'}")
    for pair in sorted(pairs, key=lambda p: (p["source"], p["version"])):
        state = checkout_state(pair["path"], pair["revision"], pair["version"])
        action = {"present": "reuse", "missing": "clone"}.get(state, "PROBLEM: " + state)
        print(f"  {pair['source']:12s} {pair['version']:14s} {action:6s} {len(pair['problems']):3d} problems "
              f"{len(pair['modules']):3d} modules  {pair['path']}")
    if args.plan:
        return 0

    # 2. REPLs, 3. projects.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    logs = base / "logs" / f"prepare_{stamp}"
    repl_errors = {}
    for version in repls:
        try:
            build_repl(version, base, config, logs)
            print(f"REPL {version}: ready", flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            repl_errors[version] = f"REPL {version}: {error}"
            print(f"REPL {version}: FAILED {str(error).splitlines()[0]}", flush=True)
    entries = []
    for pair in pairs:
        entry = prepare_pair(pair, logs)
        entries.append(entry)
        detail = entry.get("error") or "; ".join(f"{m}: {e}" for m, e in entry["failed_modules"].items())
        print(f"{entry['source']:12s} {entry['version']:14s} {entry['status']:20s} {entry['seconds']:7.0f} s"
              f"{'  ' + detail.splitlines()[0] if detail else ''}", flush=True)

    # 4. Config, readiness, report.
    for entry in entries:  # setup_versions.py reads mathlib_cache.
        project = config["projects"][entry["source"]]
        if "mathlib_cache" not in project and entry["status"] != "failed":
            project["mathlib_cache"] = mathlib_olean(Path(entry["path"])) is not None
    if config != original:
        shutil.copy(config_path, config_path.with_name(f"{config_path.name}.before_prepare_{stamp}"))
        config_path.write_text(json.dumps(config, indent=2) + "\n")
    problems = problem_status(rows, base, config, entries, repl_errors)
    ready = sum(p["ready"] for p in problems.values())
    for name, problem in problems.items():
        if not problem["ready"]:
            print(f"NOT READY {name}: {problem['error'].splitlines()[0]}")
    version_failures = [e for e in entries if e["status"] != "ready"]
    print(f"{ready}/{len(rows)} problems ready to run; {len(version_failures)} of {len(entries)} environments "
          f"incomplete (their version checks stay unmeasured); config {config_path}")
    report_path = base / "logs" / f"prepare_{stamp}.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps({"input": str(args.input.resolve()), "config": str(config_path),
                                       "repl_errors": repl_errors,
                                       "environments": entries, "problems": problems}, indent=2) + "\n")
    print(f"Report: {report_path}")
    return 0 if ready == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
