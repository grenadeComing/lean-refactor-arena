# File: builds the system prompt. common.txt is the shared text (tools, rules, scoring); three placeholders in it are
# filled with strategy.md (generic refactoring advice), run_policy.txt (how the run works for the model) and the
# stage text: discovery.txt in the first phase, refinement.txt after the switch.

from pathlib import Path

HERE = Path(__file__).parent


# this is for: the full system prompt of one stage ("discovery" or "refinement").
def system_prompt(stage):
    if stage not in ("discovery", "refinement"):
        raise ValueError(f"Unknown stage: {stage}")
    return ((HERE / "common.txt").read_text()
            .replace("{{strategy}}", (HERE / "strategy.md").read_text().strip())
            .replace("{{run_policy}}", (HERE / "run_policy.txt").read_text())
            .replace("{{stage_policy}}", (HERE / f"{stage}.txt").read_text()))
