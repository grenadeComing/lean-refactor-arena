# File: the logs of one problem: log.jsonl (every event as JSON, for analysis) and conversation.log (the same,
# readable).

import json
from pathlib import Path

from .tool_output import readable


# this is for: writing the log events of one problem.
class RunLog:
    # this is for: the directory the two log files go to.
    def __init__(self, directory):
        self.directory = Path(directory)

    # this is for: logging one event (to both files).
    def __call__(self, event, **data):
        with (self.directory / "log.jsonl").open("a") as file:
            file.write(json.dumps({"event": event, **data}, ensure_ascii=False) + "\n")
        self.write_readable(event, **data)

    # this is for: the readable form of an event in conversation.log.
    def write_readable(self, event, **data):
        blocks = []
        step = data.get("step", "-")
        if event in ("input", "phase_transition"):
            if event == "phase_transition":
                blocks.append(f"step: {step} | role: runner | phase_transition\n"
                              f"{data['from_phase']} -> {data['to_phase']}; checkpoint: {data['checkpoint_path']}; "
                              f"fresh prompt_bound: {data['prompt_bound']}")
            for message in data["messages"]:
                content = message.get("content") or ""
                if message["role"] == "user":
                    content = readable(json.loads(content))[0]
                blocks.append(f"step: {step if event == 'phase_transition' else 0} | role: {message['role']}\n{content}")
        elif event == "response":
            response = data["response"]
            choices = response.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            block = f"step: {step} | role: assistant\n"
            error = response.get("error") or (choices[0].get("error") if choices else None)
            if error:
                block += f"error:\n{readable(error)[0]}\n"
            if message.get("content"):
                block += message["content"] + "\n"
            for call in message.get("tool_calls") or []:
                function = call["function"]
                try:
                    arguments = json.loads(function["arguments"])
                except (ValueError, TypeError):
                    arguments = function["arguments"]
                block += f"tool_calling: {function['name']}\nargs:\n{readable(arguments)[0]}"
            blocks.append(block)
        elif event == "tool":
            result = {k: v for k, v in data["result"].items()
                      if k not in {"format", "sections", "section_count", "note"}}
            blocks.append(f"step: {step} | role: tool\ntool_name: {data['call']['function']['name']}\n"
                          f"elapsed: {data['elapsed_seconds']:.2f}s\nresult:\n{readable(result)[0]}")
        elif event == "runner_tool":
            blocks.append(f"step: {step} | role: runner\ntool_name: {data['tool_name']}\n"
                          f"args:\n{readable(data['args'])[0]}\n"
                          f"elapsed: {data['elapsed_seconds']:.2f}s\nresult:\n{readable(data['result'])[0]}")
        elif event == "control":
            blocks.append(f"step: {step} | role: runner\n{data['content']}")
        elif event in ("baseline", "score_reference", "selection", "stop", "error", "provider_error", "lean_search_health"):
            result = {k: v for k, v in data.get("result", data).items()
                      if k not in {"format", "sections", "section_count", "note"}}
            blocks.append(f"step: {step} | role: runner | event: {event}\n{readable(result)[0]}")
        if blocks:
            with (self.directory / "conversation.log").open("a") as file:
                file.write("\n\n".join(blocks).rstrip() + "\n\n")
