# File: talking to the model server: one chat request (streamed), assembled into a plain dict, with retries for errors
# that happen before any reply was produced (overload, server errors, dropped connections).

import os
import time

import httpx

import settings

# Waits between retries of one request, in seconds; after the last one the error ends the problem's requests.
RETRY_DELAYS = (5, 15, 45, 90, 180, 300, 300, 300)
# Errors inside a streamed reply that are transient (other stream errors are not retried).
STREAM_MARKERS = ("Too many requests", "too many requests", "rate limit", "error occurred in model serving",
                  "STOP_ENGINE_ABORT", "Inference engine abort")


# this is for: creating the client for the model server described by `model` (settings.MODEL; vLLM needs no key).
def make_client(model):
    from openai import OpenAI
    key = os.environ.get(model["api_key_env"], "") if model["api_key_env"] else "EMPTY"
    if not key:
        raise ValueError(f"Set {model['api_key_env']}")
    return OpenAI(base_url=model["base_url"], api_key=key, timeout=settings.REQUEST_TIMEOUT_SECONDS, max_retries=0)


# this is for: waiting until the model server answers before a problem's first request. run.py starts while
# preparation/serve.sh may still be downloading or loading the model (the Lean setup runs on the CPUs meanwhile).
# Gives up at `stop` (Unix time) if one is set; returns whether the server answered.
def wait_for_server(client, log, stop=None, interval=10):
    started = time.time()
    while True:
        try:
            client.models.list()
            break
        except Exception as error:   # not up yet: connection refused, or an error while the model loads
            if stop is not None and time.time() >= stop:
                log("model_server_wait", seconds=round(time.time() - started), ready=False, error=str(error)[:200])
                return False
            time.sleep(interval)
    if time.time() - started >= interval:
        log("model_server_wait", seconds=round(time.time() - started), ready=True)
    return True


# this is for: turning a streamed reply (many small chunks) into the same shape as a normal reply: one message with
# its text, its tool calls and the usage numbers. Thinking text is kept as message["reasoning"].
def collect_stream(stream):
    raw, message, finish, calls, reasoning = {}, {"role": "assistant", "content": ""}, None, {}, []
    for chunk in stream:
        data = chunk.model_dump(exclude_none=True)
        for key in ("id", "model", "created"):
            if key in data:
                raw.setdefault(key, data[key])
        if data.get("usage"):
            raw["usage"] = data["usage"]
        for choice in data.get("choices") or []:
            delta = choice.get("delta") or {}
            message["content"] += delta.get("content") or ""
            reasoning.append(delta.get("reasoning_content") or delta.get("reasoning") or "")
            for call in delta.get("tool_calls") or []:
                entry = calls.setdefault(call.get("index", len(calls)),
                                         {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                function = call.get("function") or {}
                entry["id"] = entry["id"] or call.get("id") or ""
                # The name arrives once (some servers repeat it in later chunks), so it is not concatenated.
                entry["function"]["name"] = entry["function"]["name"] or function.get("name") or ""
                entry["function"]["arguments"] += function.get("arguments") or ""
            finish = choice.get("finish_reason") or finish
    if "".join(reasoning):
        message["reasoning"] = "".join(reasoning)
    for index, entry in calls.items():
        entry["id"] = entry["id"] or f"call_{index}"  # tool replies must name the call they answer
    if calls:
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    raw["choices"] = [{"index": 0, "message": message, "finish_reason": finish}]
    return raw


# this is for: deciding whether an error is worth retrying. Only errors before any reply was produced: rate limits
# (429), server errors (5xx), errors inside the stream, dropped connections, and false content-safety rejections of
# proof text. Returns a short label, or None for errors that must not be retried (e.g. quota or a bad request).
def retryable(error):
    code = getattr(error, "status_code", None)
    text = str(getattr(error, "body", None) or "") + " " + str(error)
    if code == 429:
        return None if "insufficient_quota" in text or "Arrearage" in text else "rate limit"
    if isinstance(code, int) and 500 <= code < 600:
        return "server error"
    if type(error).__name__ == "APIError" and code is None and any(marker in text for marker in STREAM_MARKERS):
        return "error inside the stream"   # e.g. Qwen Cloud's "[Too many requests.]" or an inference engine abort
    if type(error).__name__ in {"APIConnectionError", "APITimeoutError"} or isinstance(error, httpx.TransportError):
        return "connection dropped"
    if "inappropriate content" in text or "data_inspection_failed" in text:
        return "content filter"
    return None


# this is for: sending one request to the model and returning the reply as a dict, retrying retryable errors with
# growing waits (logged and printed). Any other error, or the last failed retry, is raised to the runner.
def request(client, body, log, step, name):
    delays = iter((*RETRY_DELAYS, None))
    attempt = 0
    while True:
        attempt += 1
        try:
            return collect_stream(client.chat.completions.create(**body, stream=True,
                                                                 stream_options={"include_usage": True}))
        except Exception as error:
            reason, delay = retryable(error), next(delays)
            if reason is None or delay is None:
                raise
            log("retry", step=step, attempt=attempt, wait_seconds=delay, reason=reason, error=str(error))
            print(f"[retry] {name}: {reason} on request {step}; retrying in {delay}s.", flush=True)
            time.sleep(delay)
