# File: downloads the prebuilt Lean environments from our Hugging Face dataset and unpacks them on a new machine.
# Usage: python preparation/restore.py --repo grenadeComing/lean-refactor-envs --root DIR [--projects strata cslib ...]
# It extracts toolchains, REPLs and project checkouts (with compiled Mathlib) into DIR, installs elan if needed, and
# writes DIR/config.json (the environments config) and DIR/env.sh (puts this elan on PATH).
# What the pack does not have is compiled afterwards by preparation/build.py.

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ELAN_INIT = "https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh"


# this is for: downloading files that match the patterns from the Hugging Face dataset.
def download(repo, patterns, target, jobs):
    from huggingface_hub import snapshot_download
    return Path(snapshot_download(repo_id=repo, repo_type="dataset", allow_patterns=patterns, local_dir=target, max_workers=jobs))


# this is for: unpacking one .tar.gz archive (with pigz when available, it is faster).
def extract(archive, destination):
    destination.mkdir(parents=True, exist_ok=True)
    gzip = "pigz -dc" if shutil.which("pigz") else "gzip -dc"
    # --no-same-owner: run as root, tar would keep the packer's user id, and git then refuses the checkouts
    # ("dubious ownership"), which fails every environment.
    subprocess.run(["bash", "-o", "pipefail", "-c", f"{gzip} {archive} | tar -C {destination} --no-same-owner -xf -"],
                   check=True)


# this is for: installing elan (the Lean version manager) into DIR/elan if it is not there yet.
def install_elan(home):
    if (home / "bin" / "elan").exists():
        return
    env = dict(os.environ, ELAN_HOME=str(home))
    subprocess.run(["bash", "-c", f"curl -sSfL {ELAN_INIT} | sh -s -- -y --no-modify-path --default-toolchain none"],
                   env=env, check=True)


# this is for: the command line: read the manifest, download and unpack the archives, write config.json and env.sh.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="Hugging Face dataset with the archives")
    parser.add_argument("--local", type=Path, help="A local folder with the same layout instead of --repo")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--projects", nargs="*", help="Only these projects (default: all in the manifest)")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.local:
        source = args.local.resolve()
    else:
        source = download(args.repo, ["manifest.json", "README.md"], root / "_download", args.jobs)
    manifest = json.loads((source / "manifest.json").read_text())
    packages = [p for p in manifest["packages"] if p["kind"] != "project" or not args.projects or p["project"] in args.projects]
    versions = {p["lean_version"] for p in packages if p["kind"] == "project"}
    packages = [p for p in packages if p["kind"] == "project" or (p["kind"] == "repl" and p["lean_version"] in versions)
                or (p["kind"] == "toolchain" and p["name"].rsplit("---", 1)[-1] in versions)]
    if not args.local:
        source = download(args.repo, [p["path"] for p in packages], root / "_download", args.jobs)
    install_elan(root / "elan")

    # this is for: unpacking one archive into its place (toolchain, REPL or project), skipping ones already there.
    def place(package):
        archive = source / package["path"]
        if package["kind"] == "toolchain":
            destination = root / "elan" / "toolchains"
        elif package["kind"] == "repl":
            destination = root / "repl"
        else:
            destination = root / "projects" / package["project"]
        name = package["path"].rsplit("/", 1)[-1].removesuffix(".tar.gz")
        if not (destination / name).exists():
            extract(archive, destination)
        print(f"  {package['path']}", flush=True)

    with ThreadPoolExecutor(min(args.jobs, 4)) as pool:
        list(pool.map(place, packages))
    config = {"projects": {}, "repls": {}, "version_projects": {}, "version_checks": "selection", "version_check_timeout": 1800}
    for p in packages:
        if p["kind"] == "repl":
            config["repls"][p["lean_version"]] = {"path": f"repl/{p['lean_version']}", "revision": p["revision"]}
        elif p["kind"] == "project":
            path = f"projects/{p['project']}/{p['lean_version']}"
            config["version_projects"].setdefault(p["project"], {})[p["lean_version"]] = path
            if p["main"]:
                config["projects"][p["project"]] = {"path": path, "lean_version": p["lean_version"], "revision": p["revision"],
                                                    "repository": p.get("repository"), "mathlib_cache": p.get("mathlib_cache")}
    (root / "config.json").write_text(json.dumps(config, indent=2) + "\n")
    (root / "env.sh").write_text(f"export ELAN_HOME={root / 'elan'}\nexport PATH=$ELAN_HOME/bin:$PATH\n"
                                 f"export ENVIRONMENTS_CONFIG={root / 'config.json'}\n")
    print(f"Restored {len(packages)} archives into {root}; next: source {root / 'env.sh'}", flush=True)


if __name__ == "__main__":
    main()
