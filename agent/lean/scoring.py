# File: the score of a proof, measured like the Arena does: length (Lean syntax tokens without comments), heartbeats
# (measured with the helper in metrics.lean), and whether the unchanged proof compiles in the problem's other
# Lean versions (zero-shot). Length and heartbeats are reductions versus the reference proof; Combined = (length
# + heartbeats + zero-shot) / 3.

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess

from preparation.environments import git_revision, read_environments
from .repl import ReplError, response_errors
from ..tool_output import prepare_result
from .versions import check_version
from preparation.environments import version_root


# this is for: removing Lean comments (nested /- -/ and --) before counting tokens, keeping strings intact.
def without_comments(text):
    out, i, depth = [], 0, 0
    while i < len(text):
        if text.startswith("/-", i):
            depth += 1
            out.append(" ")
            i += 2
        elif depth and text.startswith("-/", i):
            depth -= 1
            i += 2
        elif depth:
            out.append("\n" if text[i] == "\n" else " ")
            i += 1
        elif text.startswith("--", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif text[i] == '"':
            start = i
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            out.append(text[start:i])
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


# this is for: scoring the candidates of one problem and caching the results.
class CandidateScorer:
    # this is for: setting up the scorer: the measurement helper and the environments config (for other versions).
    def __init__(self, compiler, candidates, environments):
        self.compiler, self.candidates = compiler, candidates
        self.base, self.config = read_environments(environments)
        self.helper = Path(__file__).with_name("metrics.lean").read_text()
        self.measurements, self.version_cache = {}, {}
        # Other Lean versions are checked only at selection (verify_versions), not for every scored candidate.
        self.check_all_versions = False
        self.helper_env, self.helper_generation = None, -1
        self.evaluation_counts = {}

    # this is for: identifying the environment a measurement runs in (project path, Lean version, commit), so a cached
    # score is never reused across environments.
    def environment(self):
        root = self.compiler.repl.project_root
        version = (root / "lean-toolchain").read_text().strip().split(":")[-1]
        try:
            revision = git_revision(root)
        except subprocess.SubprocessError:
            revision = None
        return {"project_root": str(root), "version": version, "revision": revision}

    # this is for: compiling a proof and measuring its tokens and heartbeats in the REPL (cached per proof).
    def measure(self, proof, environment):
        key = hashlib.sha256((json.dumps(environment, sort_keys=True) + self.helper
                              + self.compiler.case["context"] + self.compiler.declaration(proof)).encode()).hexdigest()
        if key in self.measurements:
            return self.measurements[key]
        checked = self.compiler.run(proof)
        if not checked.get("valid"):
            return {"valid": False, "tokens": None, "heartbeats": None, "check": checked}
        repl = self.compiler.repl
        repl.ensure_base()
        if self.helper_generation != repl.generation:
            loaded = repl.load_helper(self.helper)
            if response_errors(loaded):
                raise ReplError(f"Cannot load measurement helper: {response_errors(loaded)}")
            self.helper_env, self.helper_generation = loaded["env"], repl.generation
        # A /-! module docstring is a command itself. It must stay outside the counter.
        prefix = without_comments(self.compiler.case.get("declaration_prefix", ""))
        declaration = prefix + self.compiler.case["statement"] + " :=\n" + "\n".join("  " + s for s in proof.splitlines())
        measured = repl.send({"cmd": "#agent_measure " + json.dumps(proof, ensure_ascii=False)
                             + " in\n" + declaration, "env": self.helper_env})
        text = "\n".join(str(m.get("data", "")) for m in measured.get("messages", []))
        match = re.search(r"^AGENT_METRICS (\d+) (\d+)$", text, re.MULTILINE)
        if response_errors(measured) or measured.get("sorries") or match is None:
            return {"valid": True, "tokens": None, "heartbeats": None,
                    "error": "Measurement failed", "measurement": measured}
        result = {"valid": True, "tokens": int(match[1]), "heartbeats": int(match[2])}
        self.measurements[key] = result
        return result

    # this is for: the proof's result in each Lean version the problem lists: the current version passes when the
    # proof is valid; the others are compiled only inside verify_versions, else marked deferred.
    def versions(self, proof, candidate_id, environment, valid):
        case = self.compiler.case
        listed = {v: rev for entry in case.get("version_info", []) for v, rev in entry.items()}
        results = []
        for version, revision in listed.items():
            if not valid:
                results.append({"version": version, "revision": revision, "status": "not_checked", "passed": None})
                continue
            if (version, revision) == (environment["version"], environment["revision"]):
                results.append({"version": version, "revision": revision,
                                "status": "passed" if valid else "failed", "passed": bool(valid)})
                continue
            if not self.check_all_versions:
                results.append({"version": version, "revision": revision, "status": "deferred", "passed": None})
                continue
            results.append(self.check_other_version(proof, candidate_id, version, revision))
        return results

    # this is for: one proof in one other listed Lean version, compiled once and cached per proof and checkout.
    def check_other_version(self, proof, candidate_id, version, revision):
        case = self.compiler.case
        root = version_root(case, version, revision, self.base, self.config)
        # Include the actual checkout identity so a changed environment cannot reuse a result.
        try:
            identity = (git_revision(root), (root / "lean-toolchain").read_text()) if root.is_dir() else None
        except (OSError, subprocess.SubprocessError):
            identity = None
        key = (proof, version, revision, str(root), identity)
        if key in self.version_cache:
            return self.version_cache[key]
        checked = check_version(case, proof, version, revision, root,
                                self.candidates.directory / "tool_outputs" / candidate_id,
                                timeout=self.config.get("version_check_timeout", self.compiler.repl.startup_timeout),
                                deadline=self.compiler.repl.deadline)
        if checked["passed"] is not None:
            self.version_cache[key] = checked
        return checked

    # this is for: compiling several candidates in the other listed Lean versions at the same time (selection only).
    # Only these Lean processes run in parallel; verify_versions then scores each candidate from the cache, one by
    # one. A compile that fails here is simply compiled again by verify_versions.
    def prefetch_versions(self, candidate_ids):
        listed = {v: rev for entry in self.compiler.case.get("version_info", []) for v, rev in entry.items()}
        environment = self.environment()
        jobs = [(self.candidates.proof(cid), cid, version, revision) for cid in candidate_ids
                for version, revision in listed.items()
                if (version, revision) != (environment["version"], environment["revision"])]

        # this is for: one compile of the batch; an error leaves it uncached.
        def compile_one(job):
            try:
                self.check_other_version(*job)
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=max(1, len(candidate_ids))) as pool:
            list(pool.map(compile_one, jobs))

    # this is for: checking the given candidates in all listed Lean versions now (used at selection).
    def verify_versions(self, candidate_ids):
        previous = self.check_all_versions
        self.check_all_versions = True
        try:
            return {candidate_id: self.run(candidate_id) for candidate_id in candidate_ids}
        finally:
            self.check_all_versions = previous

    # this is for: the full score of one candidate: measurement, version results, reductions versus the reference and
    # Combined; saved with the candidate and returned for the model.
    def run(self, candidate_id):
        try:
            proof = self.candidates.proof(candidate_id)
            environment = self.environment()
            if candidate_id != "candidate0" and (self.candidates.entries[0]["metrics"] or {}).get("environment") != environment:
                self.run("candidate0")
            previous_exchanges = self.compiler.repl.exchanges
            self.compiler.repl.exchanges = []
            try:
                measurement = self.measure(proof, environment)
                versions = self.versions(proof, candidate_id, environment, measurement["valid"])
                baseline = measurement if candidate_id == "candidate0" else self.candidates.entries[0]["metrics"] or {}
                # this is for: the percent reduction of one metric versus the reference.
                def reduction(key):
                    old, new = baseline.get(key), measurement.get(key)
                    return 100 * (1 - new / old) if old and new is not None else None
                length, heartbeats = reduction("tokens"), reduction("heartbeats")
                passed = sum(v["passed"] is True for v in versions)
                checked = sum(v["passed"] is not None for v in versions)
                zero_shot = 100 * passed / len(versions) if versions and checked == len(versions) else None
                complete = measurement["valid"] and all(v is not None for v in (length, heartbeats, zero_shot))
                metrics = {
                    "candidate_id": candidate_id, "valid": measurement["valid"],
                    "tokens": measurement["tokens"], "heartbeats": measurement["heartbeats"],
                    "length_reduction_pct": length, "heartbeat_reduction_pct": heartbeats,
                    "zero_shot_pct": zero_shot,
                    "combined_pct": (length + heartbeats + zero_shot) / 3 if complete else None,
                    "evaluation_complete": complete, "versions_passed": passed,
                    "versions_checked": checked, "versions_total": len(versions),
                    "length_method": "lean_syntax_tokens_without_comments", "official_score": False,
                    "environment": environment,
                    "versions": [{k: v for k, v in result.items() if k not in {"stdout", "stderr"}} for result in versions],
                }
                previous = self.candidates.get(candidate_id).get("metrics") or {}
                cached = metrics == {k: v for k, v in previous.items() if k != "output_path"}
                if cached:
                    metrics = previous
                else:
                    count = self.evaluation_counts.get(candidate_id, 0) + 1
                    self.evaluation_counts[candidate_id] = count
                    full = prepare_result({**metrics, "measurement": measurement, "version_details": versions},
                                          self.candidates.directory, f"score_{candidate_id}_{count:03d}",
                                          title=f"Score {candidate_id}", exchanges=self.compiler.repl.exchanges)
                    metrics["output_path"] = full["output_path"]
                    self.candidates.set_metrics(candidate_id, metrics)
                result = {k: v for k, v in metrics.items() if k not in {"environment", "versions"}}
                result.update(ok=True, cached=cached, metrics_path=self.candidates.get(candidate_id)["metrics_path"],
                              **self.candidates.feedback())
                if not complete:
                    result["note"] = "Incomplete evaluation: read metrics_path/output_path. No Combined score is inferred from missing metrics."
                return result
            finally:
                self.compiler.repl.exchanges = previous_exchanges
        except (OSError, ValueError, ReplError, TimeoutError, subprocess.SubprocessError) as error:
            # Error feedback follows the same file-backed contract as successful evaluations.
            count = self.evaluation_counts.get("errors", 0) + 1
            self.evaluation_counts["errors"] = count
            return prepare_result({"ok": False, "candidate_id": candidate_id, "error": str(error)},
                                  self.candidates.directory, f"score_error_{count:03d}", exchanges=[])
