# File: packs compiled Lean environments into archives for upload to our Hugging Face dataset (optional step: after
# preparation/build.py compiled new things, packing them lets another machine restore them instead of compiling).
# Usage: python preparation/pack.py --config ENVS/config.json --input PROBLEMS.jsonl --out DIR [--elan ELAN_HOME]
# Every (project, Lean version) the problems list becomes projects/<project>/<version>.tar.gz, every REPL
# repl/<version>.tar.gz, every toolchain toolchains/<name>.tar.gz; manifest.json lists them with checksums.
# Archives keep git metadata (version checks compare revisions) and drop build logs. Upload DIR with huggingface-cli.

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preparation.environments import read_environments, version_root  # noqa: E402


# this is for: the checksum written to manifest.json, so a restore can verify each archive.
def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 24), b""):
            digest.update(block)
    return digest.hexdigest()


# this is for: making one tar.gz of a directory (stored under the folder name `name`).
def pack(source_dir, name, target):
    """tar.gz of source_dir stored under the top-level folder `name`."""
    target.parent.mkdir(parents=True, exist_ok=True)
    gzip = "pigz -p 4" if shutil.which("pigz") else "gzip"
    partial = target.with_suffix(target.suffix + ".partial")
    command = (f"tar -C {source_dir.parent} --exclude=.lake/build/log --transform 's,^{source_dir.name},{name},' "
               f"-cf - {source_dir.name} | {gzip} > {partial}")
    subprocess.run(["bash", "-o", "pipefail", "-c", command], check=True)
    partial.rename(target)
    return target


# this is for: the command line: find every project version, REPL and toolchain the problems need, pack each one,
# and write manifest.json.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--elan", type=Path, default=Path(os.environ.get("ELAN_HOME", Path.home() / ".elan")))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    base, config = read_environments(args.config)
    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line.strip()]
    jobs, entries = [], []
    pairs = {}
    for row in rows:
        project = config["projects"][row["source"]]
        for entry in row["version_info"]:
            for version, revision in entry.items():
                key = (row["source"], version)
                pairs.setdefault(key, {"revision": revision, "problems": [], "main": (version, revision) == (project["lean_version"], project["revision"])})
                pairs[key]["problems"].append(row["name"])
    for (source, version), info in sorted(pairs.items()):
        root = (base / config["projects"][source]["path"]).resolve() if info["main"] else version_root({"source": source}, version, info["revision"], base, config)
        path = Path("projects") / source / f"{version}.tar.gz"
        entries.append({"path": str(path), "kind": "project", "project": source, "lean_version": version, "revision": info["revision"],
                        "main": info["main"], "repository": config["projects"][source].get("repository"),
                        "mathlib_cache": config["projects"][source].get("mathlib_cache"), "problems": sorted(info["problems"])})
        jobs.append((root, version, args.out / path))
    for version, repl in sorted(config["repls"].items()):
        path = Path("repl") / f"{version}.tar.gz"
        entries.append({"path": str(path), "kind": "repl", "lean_version": version, "revision": repl["revision"]})
        jobs.append(((base / repl["path"]).resolve(), version, args.out / path))
    for toolchain in sorted((args.elan / "toolchains").iterdir()):
        path = Path("toolchains") / f"{toolchain.name}.tar.gz"
        entries.append({"path": str(path), "kind": "toolchain", "name": toolchain.name})
        jobs.append((toolchain.resolve(), toolchain.name, args.out / path))
    missing = [str(root) for root, _, _ in jobs if not root.is_dir()]
    if missing:
        raise SystemExit("Missing directories:\n" + "\n".join(missing))
    print(f"{len(jobs)} archives -> {args.out}", flush=True)

    # this is for: packing one archive (run in parallel) and returning its manifest entry.
    def run(job):
        root, name, target = job
        if not target.exists():
            pack(root, name, target)
        print(f"  {target.relative_to(args.out)}  {target.stat().st_size / 1e9:.1f} GB", flush=True)
        return target

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(run, jobs))
    for entry in entries:
        target = args.out / entry["path"]
        entry.update(bytes=target.stat().st_size, sha256=sha256(target))
    manifest = {"description": "Prebuilt Lean environments for the Lean Refactor Arena warm-up problems (Linux x86_64)",
                "questions": str(args.input), "packages": entries}
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copy(Path(__file__).with_name("PACKAGES.md"), args.out / "README.md")
    print(f"total {sum(e['bytes'] for e in entries) / 1e9:.1f} GB in {len(entries)} archives; manifest.json and README.md written", flush=True)


if __name__ == "__main__":
    main()
