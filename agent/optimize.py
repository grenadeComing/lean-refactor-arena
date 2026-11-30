# File: Model-free mechanical simplification of a checked proof (local Lean only, no API cost).

import re
import time

from .lean.profile import ProofProfiler, head
from .lean.repl import ReplError
from .tools.lean_try_tool import replace_span


SUGGESTING = ("simp", "simp_all", "dsimp", "simp_arith")
EXPENSIVE = ("simp", "simp_all", "simp_arith", "dsimp", "norm_num", "nlinarith", "linarith", "positivity", "omega",
             "aesop", "grind", "decide", "tauto", "field_simp", "ring_nf", "polyrith", "simpa")
ALTERNATIVES = ("rfl", "trivial", "simp", "omega", "linarith", "norm_num", "positivity", "simp_all", "decide")
EPSILON = 0.1  # points of length + heartbeat reduction; below this a change is measurement noise


# this is for: the heartbeat pass (runner only, no model): try cheaper equivalent tactics at the slow tactics of a
# valid proof and keep each change that compiles and scores better.
class ProofOptimizer:

    # this is for: setting up the pass with the compile tool, scorer and candidate store (it profiles with
    # ProofProfiler).
    def __init__(self, compiler, scorer, candidates):
        self.compiler, self.scorer, self.candidates = compiler, scorer, candidates
        self.profiler = ProofProfiler(compiler)

    # this is for: the value of a measured proof (length + heartbeat reduction versus the reference).
    def points(self, measured):
        reference = self.candidates.entries[0].get("metrics") or {}
        if not measured.get("valid") or measured.get("tokens") is None or measured.get("heartbeats") is None:
            return None
        if not reference.get("tokens") or not reference.get("heartbeats"):
            return None
        return (100 * (1 - measured["tokens"] / reference["tokens"])
                + 100 * (1 - measured["heartbeats"] / reference["heartbeats"]))

    # this is for: asking Lean (simp? / simp_all?) for a `simp only [...]` replacement at a tactic's goal.
    def suggestion(self, entry, generation):
        name = head(entry["tactic"])
        if name not in SUGGESTING or re.match(rf"{re.escape(name)}\s+only\b", entry["tactic"].strip()):
            return None
        probe = name + "?" + entry["tactic"].strip()[len(name):]
        first = entry["instances"][0]
        if first["heartbeats"] is None:
            return None
        hb, _, messages = self.profiler.run(first["state"], probe, 2 * first["heartbeats"] + 50, generation)
        for message in messages:
            if "Try this:" in message:
                text = message.split("Try this:", 1)[1].strip()
                return re.sub(r"^\[apply\]\s*", "", text).strip() or None
        return None

    # this is for: cheaper tactics that close the same goal as the original, measured at its goal state.
    def alternatives(self, entry, generation):
        found, original = [], entry["tactic"].strip()
        options = list(ALTERNATIVES)
        if head(original) == "nlinarith":
            options.insert(0, "linarith" + original[len("nlinarith"):])
        if not entry.get("complete"):
            return []
        for option in options:
            if option == original or option == head(original):
                continue
            # Every goal the tactic runs on must reach the same outcome, each within its own cost.
            total = 0
            for instance in entry["instances"]:
                hb, goals, _ = self.profiler.run(instance["state"], option, max(instance["heartbeats"], 1), generation)
                if hb is None or goals != instance["goals"]:
                    break
                total += hb
            else:
                if total < entry["heartbeats"]:
                    found.append((total, option))
        return [option for _, option in sorted(found)[:2]]

    # this is for: the possible edits for a profiled proof, slowest tactics first.
    def edits(self, proof, tactics, deadline, generation):
        lines = proof.splitlines()
        total = sum(t["heartbeats"] or 0 for t in tactics if t["leaf"])
        edits = []
        hot = sorted((t for t in tactics if t["leaf"] and t["heartbeats"] is not None and t["state"] is not None),
                     key=lambda t: -t["heartbeats"])
        for entry in hot:
            if time.monotonic() > deadline:
                break
            if entry["heartbeats"] < max(20, 0.01 * total) or head(entry["tactic"]) not in EXPENSIVE:
                continue
            replacements = [self.suggestion(entry, generation)] + self.alternatives(entry, generation)
            for text in dict.fromkeys(r for r in replacements if r and r.strip() != entry["tactic"].strip()):
                edits.append({"kind": "replace", "start": entry["pos"], "end": entry["end"], "text": text,
                              "was": entry["tactic"].strip(), "line": entry["pos"]["line"],
                              "priority": entry["heartbeats"]})
        # Deletions: redundant leaf tactics and unused `have` blocks.
        deletions = []
        for entry in tactics:
            first, last = entry["pos"]["line"], entry["end"]["line"]
            if not 2 <= first <= last <= len(lines):
                continue
            block = "\n".join(lines[first - 1:last]).strip()
            opener = lines[first - 1][:entry["pos"]["column"]].strip()
            if entry["leaf"] and opener in ("·", "."):
                # First tactic of a bullet block: delete it so the next tactic moves up (`· skip⏎ simp` → `· simp`).
                # The REPL lists no bullet tactics, so the block is read from the layout: the next tactic at the
                # same column, with only blank or deeper-indented lines in between.
                column = entry["pos"]["column"]
                following = sorted((t for t in tactics if t["pos"]["line"] > last and t["pos"]["column"] == column),
                                   key=lambda t: (t["pos"]["line"], t["pos"]["column"]))
                if following:
                    nxt = following[0]
                    between = lines[last:nxt["pos"]["line"] - 1]
                    continues = not lines[nxt["pos"]["line"] - 1][:column].strip()  # not a new bullet
                    if continues and all(not text.strip() or len(text) - len(text.lstrip()) > column
                                         for text in between):
                        deletions.append({"kind": "delete_span", "start": entry["pos"], "end": nxt["pos"],
                                          "was": entry["tactic"].strip()[:80], "line": first, "priority": len(block)})
                continue
            own_lines = block == entry["tactic"].strip()
            if own_lines and (entry["leaf"] or head(entry["tactic"]) == "have"):
                # Unused `have` blocks first, then longer lines: they save the most length when redundant.
                priority = (1_000_000 if head(entry["tactic"]) == "have" else 0) + len(block)
                deletions.append({"kind": "delete", "start_line": first, "end_line": last,
                                  "was": block.splitlines()[0][:80], "line": first, "priority": priority})
        unique = {(d["kind"], d["line"], d.get("end_line")): d for d in deletions}
        edits += sorted(unique.values(), key=lambda d: -d["priority"])[:40]
        return edits

    # this is for: where an edit lands after earlier accepted edits shifted the lines (None if it overlaps one).
    @staticmethod
    def place(edit, accepted):
        spanned = edit["kind"] in ("replace", "delete_span")
        first = edit["start"]["line"] if spanned else edit["start_line"]
        last = edit["end"]["line"] if spanned else edit["end_line"]
        shift = 0
        for start, end, delta in accepted:
            if not (last < start or first > end):
                return None, first, last
            if end < first:
                shift += delta
        return shift, first, last

    # this is for: applying one edit to the proof text.
    def apply(self, proof, edit, shift):
        if edit["kind"] in ("replace", "delete_span"):
            start = {"line": edit["start"]["line"] + shift, "column": edit["start"]["column"]}
            end = {"line": edit["end"]["line"] + shift, "column": edit["end"]["column"]}
            return replace_span(proof, start, end, edit.get("text", ""))
        lines = proof.splitlines()
        del lines[edit["start_line"] - 1 + shift:edit["end_line"] + shift]
        return "\n".join(lines).strip()

    # this is for: the whole pass on one proof until the time limit: profile, try the edits one by one, keep those
    # that compile and score better; returns the improved proof.
    def run(self, proof, time_limit):
        started = time.monotonic()
        deadline = started + time_limit
        environment = self.scorer.environment()
        proof = proof.strip()
        measured = self.scorer.measure(proof, environment)
        points = self.points(measured)
        if points is None:
            return {"ok": False, "error": "The starting proof must check and have length and heartbeat measurements."}
        start_metrics = {"tokens": measured["tokens"], "heartbeats": measured["heartbeats"]}
        try:
            tactics = self.profiler.profile(proof, started + 0.4 * time_limit)
            generation = self.compiler.repl.generation
            planned = self.edits(proof, tactics, started + 0.6 * time_limit, generation)
        except (ReplError, TimeoutError, OSError, ValueError) as error:
            return {"ok": False, "error": f"Profiling failed: {error}"}
        current, accepted, applied, tried = proof, [], [], 0
        for edit in sorted(planned, key=lambda e: (e["kind"] != "replace", -e["priority"])):
            if time.monotonic() > deadline:
                break
            shift, first, last = self.place(edit, accepted)
            if shift is None:
                continue
            try:
                trial = self.apply(current, edit, shift)
            except ValueError:  # the planned position no longer fits the proof: skip this edit, not the pass
                continue
            if not trial.startswith("by") or trial == current:
                continue
            tried += 1
            try:
                result = self.scorer.measure(trial, environment)
            except (ReplError, TimeoutError, OSError, ValueError):
                continue
            gained = self.points(result)
            if gained is None or gained <= points + EPSILON:
                continue
            delta = len(trial.splitlines()) - len(current.splitlines())
            accepted.append((first, last, delta))
            applied.append({"kind": edit["kind"], "line": first + shift, "was": edit["was"][:120],
                            "now": edit.get("text", "")[:160], "gain": round(gained - points, 2)})
            current, points, measured = trial, gained, result
        return {"ok": True, "proof": current, "changed": current != proof, "applied": applied, "tried": tried,
                "planned": len(planned), "before": start_metrics,
                "after": {"tokens": measured["tokens"], "heartbeats": measured["heartbeats"]},
                "elapsed_seconds": round(time.monotonic() - started, 1)}
