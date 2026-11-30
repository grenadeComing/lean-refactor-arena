# File: where a proof spends its heartbeats: every innermost tactic is replayed alone at the goal state it ran on,
# with a helper tactic that counts heartbeats (profile.lean). Used for the hotspots shown to the model and by
# the heartbeat pass.

from pathlib import Path
import re
import time

from .repl import ReplError, response_errors


PROFILE_HELPER = Path(__file__).with_name("profile.lean").read_text()
HEARTBEATS = re.compile(r"^AGENT_TACTIC_HB (\d+)$", re.MULTILINE)


# this is for: the first word of a tactic (e.g. simp).
def head(tactic):
    return re.match(r"\S*", tactic.strip())[0]


# this is for: whether one tactic's source span contains another's (to find the innermost tactics).
def contains(outer, inner):
    return ((outer["pos"]["line"], outer["pos"]["column"]) <= (inner["pos"]["line"], inner["pos"]["column"])
            and (inner["end"]["line"], inner["end"]["column"]) <= (outer["end"]["line"], outer["end"]["column"]))


# this is for: profiling the proofs of one problem.
class ProofProfiler:

    # this is for: setting up the profiler with the problem's compile tool.
    def __init__(self, compiler):
        self.compiler = compiler
        self.env, self.generation = None, -1

    # this is for: a REPL environment with the heartbeat-counting helper loaded (loaded again after a REPL restart).
    def environment(self):
        repl = self.compiler.repl
        repl.ensure_base()
        if self.generation != repl.generation:
            loaded = repl.load_helper(PROFILE_HELPER)
            if response_errors(loaded):
                raise ReplError(f"Cannot load profiling helper: {response_errors(loaded)}")
            self.env, self.generation = loaded["env"], repl.generation
        return self.env

    # this is for: the proof's tactics with their positions and goal states (same numbering as lean_inspect).
    def tactics(self, proof):
        response = self.compiler.repl.send({"cmd": self.compiler.declaration(proof), "env": self.environment(),
                                            "allTactics": True})
        if response_errors(response) or response.get("sorries"):
            raise ValueError("The proof must check before it can be profiled or optimized.")
        found = []
        for index, tactic in enumerate(response.get("tactics", [])):
            if isinstance(tactic.get("pos"), dict) and isinstance(tactic.get("endPos"), dict):
                found.append({"index": index, "tactic": tactic.get("tactic", ""), "state": tactic.get("proofState"),
                              "pos": self.compiler.proof_position(tactic["pos"]),
                              "end": self.compiler.proof_position(tactic["endPos"])})
        # Under `<;>` or all_goals the REPL records one entry per goal with the same span. Group them, so a
        # span is one tactic with several instances, and "innermost" means no other span inside it.
        groups = {}
        for entry in found:
            key = (entry["pos"]["line"], entry["pos"]["column"], entry["end"]["line"], entry["end"]["column"])
            group = groups.setdefault(key, {**entry, "instances": []})
            group["instances"].append({"index": entry["index"], "state": entry["state"]})
        grouped = list(groups.values())
        for entry in grouped:
            entry["leaf"] = not any(other is not entry and contains(entry, other) for other in grouped)
        return grouped

    # this is for: running one tactic at one saved goal state and measuring its heartbeats (None if it fails or hits
    # the cap).
    def run(self, state, tactic, cap=0, generation=None):
        if generation is not None and generation != self.compiler.repl.generation:
            raise ReplError("The Lean REPL restarted; recorded proof states are no longer valid.")
        text = tactic.strip().replace("\n", "\n    ")
        response = self.compiler.repl.send({"tactic": f"agent_tactic_heartbeats {cap} (first\n  | {text})",
                                            "proofState": state})
        messages = [str(m.get("data", "")) for m in response.get("messages", [])]
        found = HEARTBEATS.search("\n".join(messages))
        if response_errors(response) or found is None or response.get("sorries"):
            return None, None, messages
        return int(found[1]), response.get("goals") or [], messages

    # this is for: the heartbeats of every innermost tactic of a proof, until a deadline, summed per source span.
    def profile(self, proof, deadline):
        tactics = self.tactics(proof)
        generation = self.compiler.repl.generation
        for entry in tactics:
            entry["heartbeats"], entry["goals"] = None, None
            for instance in entry["instances"]:
                instance["heartbeats"], instance["goals"] = None, None
        for entry in (t for t in tactics if t["leaf"]):
            for instance in entry["instances"]:
                if time.monotonic() > deadline or instance["state"] is None:
                    continue
                instance["heartbeats"], instance["goals"], _ = self.run(instance["state"], entry["tactic"], 0,
                                                                        generation)
            measured = [i["heartbeats"] for i in entry["instances"] if i["heartbeats"] is not None]
            entry["complete"] = len(measured) == len(entry["instances"])
            entry["heartbeats"] = sum(measured) if measured else None
            entry["goals"] = entry["instances"][0]["goals"]
        return tactics
