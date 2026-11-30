# File: the candidate store of one problem. Every checked proof gets an ID (candidate0 is the reference), a file in
# candidates/ and, when valid, its score. The store also ranks the candidates and selects the final one.

import hashlib
import json
import math
from pathlib import Path


# this is for: identifying a proof by its text, so the same proof is stored only once.
def proof_hash(proof):
    return hashlib.sha256(proof.strip().encode()).hexdigest()


# this is for: all candidates of one problem, saved in candidates/index.json and candidates/summary.md.
class Candidates:
    # this is for: a new store whose first candidate (candidate0) is the reference proof.
    def __init__(self, directory, reference, baseline):
        self.directory = Path(directory)
        self.entries = []
        self.selected_id = None
        (self.directory / "candidates").mkdir()
        self.record(reference, baseline, step=0)

    # this is for: opening a saved store again (for analysis after a run).
    @classmethod
    def load(cls, directory):
        self = cls.__new__(cls)
        self.directory = Path(directory)
        self.entries = json.loads((self.directory / "candidates/index.json").read_text())
        selected = self.directory / "candidates/selected.json"
        self.selected_id = json.loads(selected.read_text())["candidate_id"] if selected.exists() else None
        return self

    # this is for: one candidate's record by ID.
    def get(self, candidate_id):
        entry = next((e for e in self.entries if e["candidate_id"] == candidate_id), None)
        if entry is None:
            raise ValueError(f"Unknown candidate: {candidate_id}")
        return entry

    # this is for: one candidate's proof text (refuses a file that was changed after it was saved).
    def proof(self, candidate_id):
        entry = self.get(candidate_id)
        text = (self.directory / entry["proof_path"]).read_text().strip()
        if proof_hash(text) != entry["proof_hash"]:
            raise ValueError("Candidate file changed; compile the edited proof as a new candidate.")
        return text

    # this is for: saving a checked proof: a new ID, or the existing one for a proof seen before.
    def record(self, proof, result, *, step):
        digest = proof_hash(proof)
        entry = next((e for e in self.entries if e["proof_hash"] == digest), None)
        reused = entry is not None
        if entry is None:
            candidate_id = f"candidate{len(self.entries)}"
            path = f"candidates/{candidate_id}.lean"
            (self.directory / path).write_text(proof.strip() + "\n")
            entry = {"candidate_id": candidate_id, "proof_path": path, "proof_hash": digest,
                     "step": step, "metrics": None}
            self.entries.append(entry)
        entry.update(valid=bool(result.get("valid")), compile_output_path=result.get("output_path"))
        if not entry["valid"]:
            entry["metrics"] = None
        self.save()
        return {"candidate_id": entry["candidate_id"], "proof_path": entry["proof_path"],
                "reused": reused, "scored": entry["metrics"] is not None, **self.feedback()}

    # this is for: attaching a score to a candidate (also written to its metrics file).
    def set_metrics(self, candidate_id, metrics):
        entry = self.get(candidate_id)
        entry["metrics"] = metrics
        entry["metrics_path"] = f"candidates/{candidate_id}_metrics.json"
        (self.directory / entry["metrics_path"]).write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        self.save()

    # this is for: the valid candidates from best to worst: by Combined when complete, otherwise by length + heartbeat
    # reduction (compared only between candidates with the same version results).
    def ranking(self, candidate_ids=None):
        valid = [e for e in self.entries if e["valid"] and (e.get("metrics") or {}).get("valid")
                 and (candidate_ids is None or e["candidate_id"] in candidate_ids)]
        complete = [e for e in valid if e["metrics"].get("combined_pct") is not None]
        if complete:
            return sorted(complete, key=lambda e: e["metrics"]["combined_pct"], reverse=True), "combined_pct"
        # Temporary comparison only when the same version results are available.
        # This never fills in an unknown zero-shot or Combined value.
        baseline = self.entries[0].get("metrics") or {}
        # this is for: which versions a candidate passed, to compare like with like.
        def version_results(metrics):
            return [(v["version"], v["passed"]) for v in metrics.get("versions", [])]
        partial = [e for e in valid if e["metrics"].get("zero_shot_pct") is None
                   and all(e["metrics"].get(k) is not None for k in ("length_reduction_pct", "heartbeat_reduction_pct"))
                   and version_results(e["metrics"]) == version_results(baseline)]
        return sorted(partial, key=lambda e: e["metrics"]["length_reduction_pct"]
                      + e["metrics"]["heartbeat_reduction_pct"], reverse=True), "measured_length_heartbeat"

    # this is for: the current best candidate (or None).
    @property
    def best(self):
        return next(iter(self.ranking()[0]), None)

    # this is for: the short summary attached to tool results (counts and the current best).
    def feedback(self):
        ranked, basis = self.ranking()
        best = next(iter(ranked), None)
        return {"candidate_count": len(self.entries) - 1,
                "scored_candidate_count": sum(e["metrics"] is not None for e in self.entries[1:]),
                "best_candidate_id": best["candidate_id"] if best else None,
                "best_combined_pct": best["metrics"]["combined_pct"] if best else None,
                "best_selection_basis": basis if best else None,
                "selected_candidate_id": self.selected_id,
                "candidates_path": "candidates/summary.md"}

    # this is for: selecting by the guaranteed score when version checks are incomplete; unknown versions add
    # no points to this lower bound, and never become an inferred Combined score. The normal live ranking is unchanged.
    def select_best(self):
        # this is for: comparing complete scores with conservative bounds for partially verified proofs.
        def lower_bound(entry):
            metrics = entry.get("metrics") or {}
            if not entry["valid"] or not metrics.get("valid"):
                return -math.inf
            combined = metrics.get("combined_pct")
            if combined is not None and math.isfinite(combined):
                return combined
            length, heartbeat = metrics.get("length_reduction_pct"), metrics.get("heartbeat_reduction_pct")
            if length is None or heartbeat is None or not all(map(math.isfinite, (length, heartbeat))):
                return -math.inf
            total = metrics.get("versions_total") or 0
            passed = metrics.get("versions_passed") or 0
            known_zero_shot = 100 * passed / total if total else 0
            return (length + heartbeat + known_zero_shot) / 3

        entry = max(self.entries, key=lambda e: (lower_bound(e),
                    (e.get("metrics") or {}).get("combined_pct") is not None))
        bound = lower_bound(entry)
        if not math.isfinite(bound):
            entry, basis = self.entries[0], "reference"
        else:
            basis = "combined_pct" if entry["metrics"].get("combined_pct") is not None else "combined_lower_bound"
        candidate_id = entry["candidate_id"]
        metrics = entry.get("metrics") or {}
        selection = {"candidate_id": candidate_id, "proof_path": entry["proof_path"],
                     "proof_hash": entry["proof_hash"], "metrics_path": entry.get("metrics_path"),
                     "combined_pct": metrics.get("combined_pct"),
                     "evaluation_complete": metrics.get("evaluation_complete", False),
                     "selection_basis": basis, "selected_by": "runner",
                     "combined_lower_bound_pct": bound if math.isfinite(bound) else None,
                     "compile_output_path": entry.get("compile_output_path")}
        try:
            self.proof(candidate_id)
        except (ValueError, OSError) as error:
            selection.update(ok=False, valid=False, error=str(error))
        else:
            selection.update(ok=bool(entry["valid"]), valid=bool(entry["valid"]))
            self.selected_id = candidate_id if entry["valid"] else None
        (self.directory / "candidates/selected.json").write_text(json.dumps(selection, indent=2) + "\n")
        self.save()
        return selection

    # this is for: writing index.json and the readable summary.md table.
    def save(self):
        (self.directory / "candidates/index.json").write_text(
            json.dumps(self.entries, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        lines = ["# Candidates", "", "candidate0 is the reference. Scores come only from the local scorer.",
                 "An em dash means unmeasured; incomplete evaluations have no Combined score.", "",
                 "| Candidate | Compiles | Length ↓ % | HB ↓ % | Zero-shot % | Combined % | Versions |",
                 "|---|---|---:|---:|---:|---:|---|"]
        for entry in self.entries:
            metrics = entry.get("metrics") or {}
            # this is for: formatting one percentage cell of the table.
            def pct(key):
                value = metrics.get(key)
                return "—" if value is None else f"{value:.2f}"
            versions = (f"{metrics['versions_passed']}/{metrics['versions_total']}"
                        f" ({metrics['versions_checked']} checked)" if "versions_total" in metrics else "—")
            lines.append(f"| [{entry['candidate_id']}]({entry['candidate_id']}.lean) | "
                         f"{'yes' if entry['valid'] else 'no'} | {pct('length_reduction_pct')} | "
                         f"{pct('heartbeat_reduction_pct')} | {pct('zero_shot_pct')} | {pct('combined_pct')} | {versions} |")
        if self.best:
            lines += ["", f"Best local candidate: {self.best['candidate_id']} ({self.ranking()[1]})."]
        if self.selected_id:
            lines += ["", f"Selected: {self.selected_id}. See selected.json for the saved compilation record."]
        (self.directory / "candidates/summary.md").write_text("\n".join(lines) + "\n")
