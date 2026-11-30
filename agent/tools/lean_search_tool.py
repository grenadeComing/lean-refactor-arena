# File: the lean_search tool: natural-language search over Mathlib through the public LeanSearch server.

from datetime import datetime, timezone
import time

import requests

from .base_tool import BaseTool


SEARCH_URL = "https://leansearch.net/search"
HEALTH_QUERY = "For every natural number n, n + 0 = n."
ERROR_DETAIL_CHARS = 500
RESPONSE_EXCERPT_CHARS = 1000


# this is for: searching Mathlib by a description.
class LeanSearchTool(BaseTool):
    name = "lean_search"
    description = "Search Mathlib with natural language. Check results in the current Lean environment."
    parameters = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "top_k": {"type": "integer"}},
        "required": ["query"], "additionalProperties": False,
    }

    # this is for: the tool call: query the server and return the top names with their statements.
    def run(self, query: str, top_k: int = 5) -> dict:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 4000:
            return {"ok": False, "error": "query must contain 1–4000 characters"}
        if type(top_k) is not int:
            return {"ok": False, "error": "top_k must be an integer from 1 to 10"}
        top_k = min(max(top_k, 1), 10)  # out of range: clamp rather than spend a reply on an error
        response = None
        try:
            response = requests.post(SEARCH_URL,
                                     json={"query": [query], "num_results": top_k}, timeout=30)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], list):
                raise ValueError("Unexpected LeanSearch response")
            results = []
            for item in data[0][:top_k]:
                record = item["result"]
                results.append({
                    "name": ".".join(map(str, record["name"])),
                    "signature": record["signature"],
                    "module": ".".join(map(str, record["module_name"])),
                })
            return {"ok": True, "results": results, "verified_in_project": False}
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            result = {"ok": False, "error": type(error).__name__,
                      "error_detail": str(error)[:ERROR_DETAIL_CHARS], "url": SEARCH_URL}
            if response is not None:
                result.update(status_code=response.status_code, url=response.url or SEARCH_URL,
                              content_type=response.headers.get("Content-Type"),
                              response_excerpt=response.text[:RESPONSE_EXCERPT_CHARS])
                if response.headers.get("Retry-After"):
                    result["retry_after"] = response.headers["Retry-After"]
            return result


# this is for: testing before a run that the server answers (without it the run continues without this tool).
def check_lean_search_health():
    started = time.monotonic()
    result = LeanSearchTool().run(HEALTH_QUERY, top_k=1)
    if result.get("ok") and not result.get("results"):
        result = {**result, "ok": False, "error": "EmptyResults",
                  "error_detail": "LeanSearch returned no results for the health-check query."}
    return {"checked_at": datetime.now(timezone.utc).isoformat(),
            "query": HEALTH_QUERY, "top_k": 1, **result,
            "elapsed_seconds": round(time.monotonic() - started, 3)}
