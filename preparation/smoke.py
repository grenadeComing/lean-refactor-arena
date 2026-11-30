# File: a quick check that the model server works: a request like the runner's (a Lean task with one tool,
# thinking on); up to 3 tries; exits 1 if none returns a tool call, so an unattended start stops early.
import json
import sys
import time

from openai import OpenAI

TOOL = {"type": "function", "function": {
    "name": "lean_compile", "description": "Check a Lean 4 proof and report errors.",
    "parameters": {"type": "object", "properties": {"proof": {"type": "string"}}, "required": ["proof"]}}}
PROMPT = ("Shorten this Lean 4 proof of `theorem t (a b : Nat) : a + b = b + a` and check it with lean_compile:\n"
          "by\n  induction a with\n  | zero => simp\n  | succ n ih => omega")

client = OpenAI(base_url="http://localhost:8000/v1", api_key="none", timeout=600)
for attempt in range(1, 4):
    started = time.time()
    reply = client.chat.completions.create(model="qwen", messages=[{"role": "user", "content": PROMPT}], tools=[TOOL],
                                           tool_choice="auto", max_tokens=8192, temperature=1.0, top_p=0.95,
                                           extra_body={"top_k": 20})
    message = reply.choices[0].message
    thinking = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""
    print(f"try {attempt}: {time.time() - started:.1f}s | finish {reply.choices[0].finish_reason} | thinking "
          f"{len(thinking)} chars | content {len(message.content or '')} chars | usage {reply.usage.completion_tokens} out")
    for call in message.tool_calls or []:
        print("tool call:", call.function.name, call.function.arguments[:200])
    if message.tool_calls:
        sys.exit(0)
    print("NO TOOL CALL; content starts:", json.dumps((message.content or "")[:300]))
sys.exit(1)
