# File: Model-free length passes on a checked proof (local Lean only, no model requests).
#
# 1. Block replacement: every tactic that starts a line, together with the rest of its block, is tried against a
#    list of one-line closers at that tactic's proof state (heartbeat-capped). A closer that closes every goal there
#    replaces the whole block.
# 2. Simp-list shrinking: every `simp only [...]` (and simp_all / simpa / dsimp) is tried without `only [...]`, then
#    without each lemma in turn.
#
# Each change is applied to the whole proof, re-elaborated and measured; it is kept only if the sum of length and
# heartbeat reduction points improves.

from pathlib import Path
import json
import re
import time

from .lean import scoring
from .lean.profile import ProofProfiler
from .lean.scoring import without_comments
from .lean.repl import ReplError, response_errors
from .tools.lean_compile_tool import FORBIDDEN, proof_code
from .tools.lean_try_tool import replace_span


METRICS_HELPER = Path(scoring.__file__).with_name("metrics.lean").read_text()
# Cheap and version-stable first; `exact?` last (its suggestion replaces the block). No `grind`: version-fragile.
CLOSERS = ("rfl", "assumption", "trivial", "decide", "omega", "simp", "norm_num", "ring", "linarith",
           "positivity", "tauto", "simp_all", "aesop", "exact?")
BLOCK_EPSILON = 0.1   # points; below this a block change is not worth its risk
SIMP_EPSILON = 0.01   # points; a removed lemma saves one or two tokens, heartbeats are deterministic
MIN_NET_WHEN_HB_WORSE = 1.0  # points; local and official measurements differ by ~1 point per problem
SIMP_SITE = re.compile(r"\b(simp_all|simpa|simp_arith|simp|dsimp)\s+only\s*\[")
TOKEN = re.compile(r"[\w.'?!₀-₉ₐ-ₜ]+|[^\s\w]")


# this is for: a quick token count, to try the biggest savings first.
def token_estimate(text):
    return len(TOKEN.findall(text))


# this is for: measuring the tokens and heartbeats of a proof in one Lean call (#agent_measure).
class Measurer:

    # this is for: setting up the measurer with the compile tool.
    def __init__(self, compiler):
        self.compiler = compiler
        self.env, self.generation = None, -1

    # this is for: a REPL environment with the measuring helper loaded.
    def helper_env(self):
        repl = self.compiler.repl
        repl.ensure_base()
        if self.generation != repl.generation:
            loaded = repl.load_helper(METRICS_HELPER)
            if response_errors(loaded):
                raise ReplError(f"Cannot load measurement helper: {response_errors(loaded)}")
            self.env, self.generation = loaded["env"], repl.generation
        return self.env

    # this is for: measuring one proof (None if it fails).
    def __call__(self, proof):
        proof = proof.strip()
        if not re.match(r"^by\b", proof) or FORBIDDEN.search(proof_code(proof)):
            return {"valid": False, "error": "forbidden or not a by-proof"}
        case = self.compiler.case
        declaration = (without_comments(case.get("declaration_prefix", "")) + case["statement"] + " :=\n"
                       + "\n".join("  " + line for line in proof.splitlines()))
        response = self.compiler.repl.send({"cmd": "#agent_measure " + json.dumps(proof, ensure_ascii=False)
                                            + " in\n" + declaration, "env": self.helper_env()})
        text = "\n".join(str(m.get("data", "")) for m in response.get("messages", []))
        found = re.search(r"^AGENT_METRICS (\d+) (\d+)$", text, re.MULTILINE)
        if response_errors(response) or response.get("sorries") or found is None:
            return {"valid": False}
        return {"valid": True, "tokens": int(found[1]), "heartbeats": int(found[2])}


# this is for: the blocks that can be replaced: a tactic that starts its line plus the rest of its block.
def suffix_blocks(proof, tactics):
    lines = proof.splitlines()
    blocks, seen = [], set()
    for entry in sorted(tactics, key=lambda t: (t["pos"]["line"], t["pos"]["column"])):
        line_no, column = entry["pos"]["line"], entry["pos"]["column"]
        if line_no < 2 or line_no > len(lines) or (line_no, column) in seen:
            continue
        if len(entry["instances"]) != 1 or entry["state"] is None:
            continue
        text = lines[line_no - 1]
        indent = len(text) - len(text.lstrip())
        stripped = text.lstrip()
        start_col = indent
        if stripped[:1] in ("·", "."):
            rest = stripped[1:]
            start_col = indent + 1 + (len(rest) - len(rest.lstrip()))
        if column != start_col:
            continue
        seen.add((line_no, column))
        last = line_no
        for k in range(line_no + 1, len(lines) + 1):
            following = lines[k - 1]
            if not following.strip():
                continue
            if len(following) - len(following.lstrip()) < start_col:
                break
            last = k
        start = {"line": line_no, "column": column}
        # End at the last tactic's own end, not the line end: a closing `⟩` or `)` of an enclosing term may follow.
        ends = [(t["end"]["line"], t["end"]["column"]) for t in tactics
                if (t["pos"]["line"], t["pos"]["column"]) >= (line_no, column) and t["pos"]["line"] <= last
                and t["end"]["line"] <= last]
        end_line, end_col = max(ends) if ends else (last, len(lines[last - 1]))
        end = {"line": end_line, "column": end_col}
        if end_line == line_no:
            body = lines[line_no - 1][column:end_col]
        else:
            body = "\n".join([lines[line_no - 1][column:]] + lines[line_no:end_line - 1] + [lines[end_line - 1][:end_col]])
        blocks.append({"start": start, "end": end, "state": entry["state"], "text": body,
                       "size": token_estimate(body), "lines": last - line_no + 1})
    return sorted(blocks, key=lambda b: -b["size"])


# this is for: the position of the bracket that closes the one at open_index.
def matching_bracket(text, open_index):
    depth, i = 0, open_index
    while i < len(text):
        ch = text[i]
        if ch == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif ch in "([{⟨":
            depth += 1
        elif ch in ")]}⟩":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


# this is for: the items of a [..] list (e.g. simp lemmas) as text spans.
def list_items(text, open_index, close_index):
    items, depth, start = [], 0, open_index + 1
    for i in range(open_index + 1, close_index + 1):
        ch = text[i]
        if ch in "([{⟨":
            depth += 1
        elif ch in ")]}⟩" and i < close_index:
            depth -= 1
        if (ch == "," and depth == 0) or i == close_index:
            a, b = start, i
            while a < b and text[a].isspace():
                a += 1
            while b > a and text[b - 1].isspace():
                b -= 1
            if b > a:
                items.append((a, b))
            start = i + 1
    return items


# this is for: the simp calls with a lemma list, whose lemmas the pass tries to drop.
def simp_sites(proof):
    sites = []
    for found in SIMP_SITE.finditer(proof):
        open_index = found.end() - 1
        close_index = matching_bracket(proof, open_index)
        if close_index is None:
            continue
        sites.append({"name": found.group(1), "name_end": found.start(1) + len(found.group(1)),
                      "open": open_index, "close": close_index,
                      "items": list_items(proof, open_index, close_index),
                      "text": proof[found.start():close_index + 1]})
    return sites


# this is for: running the length pass on the proofs of one problem.
class LengthPasses:
    # this is for: setting up the pass with the reference's tokens and heartbeats (scores are relative to them).
    def __init__(self, compiler, reference, log=None, min_net_when_hb_worse=MIN_NET_WHEN_HB_WORSE):
        self.compiler = compiler
        self.reference = reference          # {"tokens", "heartbeats"} of the reference proof
        self.min_net_when_hb_worse = min_net_when_hb_worse
        self.measure = Measurer(compiler)
        self.profiler = ProofProfiler(compiler)
        self.log = log or (lambda *args, **kwargs: None)
        self.trials = {"closer_runs": 0, "measures": 0}

    # this is for: the value of a measured proof (length + heartbeat reduction versus the reference).
    def points(self, measured):
        if not measured.get("valid") or measured.get("tokens") is None:
            return None
        return (100 * (1 - measured["tokens"] / self.reference["tokens"])
                + 100 * (1 - measured["heartbeats"] / self.reference["heartbeats"]))

    # this is for: whether a change is kept: better overall, and a slower proof only for a clear net gain.
    def accept(self, old, new, old_points, new_points, epsilon):
        if new_points is None or new_points <= old_points + epsilon:
            return False
        return new["heartbeats"] <= old["heartbeats"] or new_points - old_points >= self.min_net_when_hb_worse

    # this is for: measuring a proof, with a cache.
    def measured(self, proof):
        self.trials["measures"] += 1
        try:
            return self.measure(proof)
        except (ReplError, TimeoutError, OSError, ValueError):
            return {"valid": False}

    # this is for: trying to replace each block with one closing tactic (rfl, simp, omega, ... exact?), biggest blocks
    # first.
    def replace_blocks(self, proof, current, deadline):
        points, applied, failed = self.points(current), [], set()
        while time.monotonic() < deadline:
            try:
                tactics = self.profiler.tactics(proof)
            except (ReplError, TimeoutError, OSError, ValueError):
                break
            generation = self.compiler.repl.generation
            cap = 2 * current["heartbeats"] + 50
            improved = False
            for block in suffix_blocks(proof, tactics):
                if time.monotonic() > deadline:
                    break
                if block["size"] <= 1 or block["text"] in failed:
                    continue
                best = None
                for closer in CLOSERS:
                    if closer == "exact?" and block["lines"] < 2:
                        continue
                    if token_estimate(closer) >= block["size"] and closer != "exact?":
                        continue
                    self.trials["closer_runs"] += 1
                    try:
                        hb, goals, messages = self.profiler.run(block["state"], closer, cap, generation)
                    except (ReplError, TimeoutError, OSError, ValueError):
                        hb, goals, messages = None, None, []
                    if hb is None or goals:
                        continue
                    text = closer
                    if closer == "exact?":
                        suggestion = next((m.split("Try this:", 1)[1].strip() for m in messages if "Try this:" in m), None)
                        if not suggestion:
                            continue
                        text = re.sub(r"^\[apply\]\s*", "", suggestion).strip()
                    if token_estimate(text) >= block["size"]:
                        continue
                    trial = replace_span(proof, block["start"], block["end"], text)
                    result = self.measured(trial)
                    gained = self.points(result)
                    if self.accept(current, result, points, gained, BLOCK_EPSILON) and (best is None or gained > best[0]):
                        best = (gained, trial, result, text)
                if best:
                    applied.append({"pass": "block", "line": block["start"]["line"], "lines": block["lines"],
                                    "was": block["text"][:200], "now": best[3][:200], "gain": round(best[0] - points, 2)})
                    self.log("block", line=block["start"]["line"], now=best[3][:80], gain=round(best[0] - points, 2))
                    proof, current, points = best[1], best[2], best[0]
                    improved = True
                    break
                failed.add(block["text"])
            if not improved:
                break
        return proof, current, applied

    # this is for: trying each simp without `only [...]`, then without each lemma in turn.
    def shrink_simp(self, proof, current, deadline):
        points, applied, tried = self.points(current), [], set()
        index = 0
        while time.monotonic() < deadline:
            sites = simp_sites(proof)
            if index >= len(sites):
                break
            site = sites[index]
            trials = [("drop only [...]", proof[:site["name_end"]] + proof[site["close"] + 1:])]
            items = site["items"]
            for i, (a, b) in enumerate(items):
                if len(items) == 1:
                    trial = proof[:site["open"]].rstrip() + proof[site["close"] + 1:]
                elif i < len(items) - 1:
                    trial = proof[:a] + proof[items[i + 1][0]:]
                else:
                    trial = proof[:items[i - 1][1]] + proof[b:]
                trials.append((f"drop {proof[a:b][:60]}", trial))
            accepted = False
            for label, trial in trials:
                if time.monotonic() > deadline:
                    break
                key = (site["text"], label)
                if key in tried or trial == proof:
                    continue
                tried.add(key)
                result = self.measured(trial)
                gained = self.points(result)
                if self.accept(current, result, points, gained, SIMP_EPSILON):
                    applied.append({"pass": "simp", "site": site["text"][:160], "change": label,
                                    "gain": round(gained - points, 2)})
                    proof, current, points = trial, result, gained
                    accepted = True
                    break
            if not accepted:
                index += 1
        return proof, current, applied

    # this is for: the whole pass on one proof until the time limit; returns the shortened proof and the before/after
    # numbers.
    def run(self, proof, time_limit):
        started = time.monotonic()
        proof = proof.strip()
        # Proof-state ids die with the REPL process: keep the runner's periodic restart from firing mid-pass.
        repl = self.compiler.repl
        restart_after, repl.restart_after = repl.restart_after, max(repl.restart_after, 10**9)
        try:
            start = self.measured(proof)
            if self.points(start) is None:
                return {"ok": False, "error": "The starting proof does not check or cannot be measured."}
            proof1, after1, applied1 = self.replace_blocks(proof, start, started + 0.6 * time_limit)
            proof2, after2, applied2 = self.shrink_simp(proof1, after1, started + time_limit)
        finally:
            repl.restart_after = restart_after
        return {"ok": True, "proof": proof2, "changed": proof2 != proof,
                "before": {"tokens": start["tokens"], "heartbeats": start["heartbeats"]},
                "after_blocks": {"tokens": after1["tokens"], "heartbeats": after1["heartbeats"]},
                "after": {"tokens": after2["tokens"], "heartbeats": after2["heartbeats"]},
                "applied": applied1 + applied2, "trials": dict(self.trials),
                "elapsed_seconds": round(time.monotonic() - started, 1)}
