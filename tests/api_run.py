# File: NOT part of the final pipeline. Runs run.py against Qwen Cloud's hosted API (the same open model,
# Qwen3.8-Flash) instead of our vLLM server, to test this code on machines without GPUs (e.g. the HPC cluster).
# Usage: QWENCLOUD_API_KEY=... python tests/api_run.py problems.jsonl --envs ENVS --out OUT --replies 400

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run  # noqa: E402
import settings  # noqa: E402

# The API does not count thinking against max_tokens; thinking_budget caps it instead (the same ~8k thinking room).
API_MODEL = {
    "base_url": "https://ap-northeast-1.maas.qwencloudapi.com/compatible-mode/v1", "model": "qwen3.8-flash",
    "api_key_env": "QWENCLOUD_API_KEY", "max_tokens": 8192,
    "extra_body": {"enable_thinking": True, "parallel_tool_calls": True, "thinking_budget": 8192},
}

if __name__ == "__main__":
    settings.MODEL = API_MODEL   # run.py writes settings.MODEL into every problem's job file
    sys.exit(run.main())
