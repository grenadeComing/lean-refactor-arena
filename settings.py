# File: the fixed numbers of the final design, in one place. These are decisions, not options: change them here.

# --- The model ---------------------------------------------------------------------------------------------------
# Qwen3.8-Flash-Next-FP8 served by our own vLLM on the 4x A100 node (preparation/serve.sh). No key is needed.
MODEL = {
    "base_url": "http://localhost:8000/v1", "model": "qwen", "api_key_env": None,
    # vLLM counts thinking inside max_tokens: 16384 leaves room for ~8k tokens of thinking plus the reply.
    "max_tokens": 16384,
    "extra_body": {"chat_template_kwargs": {"enable_thinking": True}, "parallel_tool_calls": True},
}
REQUEST_TIMEOUT_SECONDS = 120     # one model request (streamed); a stalled stream is retried
MAX_TOOL_CALLS_PER_REPLY = 8      # a reply with more tool calls is treated as broken

# --- Time ----------------------------------------------------------------------------------------------------------
FINAL_HOURS = 48                  # the organizers' limit for the whole benchmark, setup included
FINALIZE_MARGIN_MINUTES = 50      # model requests stop this long before the deadline; the end-of-run passes,
                                  # version checks and selection need the time (2026-11-03 szhpc replay of 60
                                  # problems: in-flight replies ~5 min, passes <= 9 min, parallel version checks
                                  # <= 17 min, so ~31 min at most)
FINAL_SAVE_MARGIN_SECONDS = 30    # stop finalization work early enough to save the selected proof and result
REFINEMENT_START = 0.6            # discovery for the first 60% of a problem's request time (or of its reply cap),
                                  # refinement after that
REFINEMENT_STAGGER = 0.02         # +-1% per problem, so 60 problems do not all rebuild at the same moment

# --- Context -------------------------------------------------------------------------------------------------------
# 2026-10-31: 80k completed the 60-worker 4x A100 test (60/60 valid, no preemptions or request retries).
# Retains more history between rebuilds; this short run does not establish a 48-hour score/throughput benefit.
REBUILD_CONTEXT_TOKENS = 60000    # actual input tokens that trigger a checkpoint rebuild
NOTES_REMINDER_AT = 0.85          # at 85% of that, the model is asked to update workspace/notes.md first
# Soft byte-based target: restores ~2.4k bytes used by longer prompts/schemas and leaves room for compact feedback.
# Separate from the actual-token rebuild trigger above; MAX_INPUT_TOKENS remains the hard input bound.
CHECKPOINT_MAX_TOKENS = 52000
MAX_INPUT_TOKENS = 131072         # hard stop: no request is sent with a larger input

# --- Lean ----------------------------------------------------------------------------------------------------------
LEAN_TIMEOUT_SECONDS = 300        # one REPL command (a proof check), unless the reference proof is slow (below)
LEAN_STARTUP_SECONDS = 900        # loading a problem's context (its file's imports) into a fresh REPL
REFERENCE_TIMEOUT_SECONDS = 1800  # the reference proof check (one final reference takes over 6 min to compile)
LEAN_TIMEOUT_PER_REFERENCE = 3    # a problem's REPL limit: max(LEAN_TIMEOUT_SECONDS, 3 x its reference check time)

STARTUP_CONCURRENCY = 8           # contexts/reference proofs loading and scoring at once; not model concurrency
BASELINE_ATTEMPTS = 3             # total attempts, only when the reference check hits a wall-clock timeout

# --- Runner passes (Lean only, no model calls) --------------------------------------------------------------------
HOTSPOTS_ON_NEW_BEST_SECONDS = 30     # profile each new best proof (skipped if expected longer); its 3 slowest tactics or blocks go back to the model
HEARTBEAT_PASS_AT_REBUILD_SECONDS = 120   # cheaper-tactic pass on the best proof before each context rebuild
LENGTH_PASS_AT_REBUILD_SECONDS = 120      # shortening pass on the best proof before each context rebuild
CHECKPOINT_HOTSPOTS_SECONDS = 60          # profile of the main proof shown in the rebuilt context (skipped if expected longer)
FINAL_HEARTBEAT_PASS_SECONDS = 240        # at the end of a problem
FINAL_LENGTH_PASS_SECONDS = 300           # at the end of a problem
# Selection: once a problem's top candidate fails a Lean version, the next candidates are compiled in the other
# versions this many at a time (2026-11-03: 4 at once checked ~4x as many candidates in the same time). Fewer when
# memory or cores are short: keep 64 GB free and count 24 GB per extra compile (~4 GB each, for up to 6 such
# problems at once), and one extra compile per 6 idle cores; at least 1, i.e. one at a time.
VERSION_CHECK_PARALLEL = 6
VERSION_CHECK_RESERVE_GB = 64
VERSION_CHECK_GB_PER_COMPILE = 24
LENGTH_PASS_MIN_NET_WHEN_HB_WORSE = 1.0   # a shorter proof that is slower must gain at least 1 point overall
