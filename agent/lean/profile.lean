/- Instrumentation used only by lean_profile and lean_optimize, never included in submitted proofs.
   Runs one tactic at a REPL proof state, reports its heartbeats (Mathlib's user-facing units) and,
   with a nonzero cap, aborts it as soon as it exceeds that many heartbeats. Names: every global name is written
   from the root, because the helper is elaborated inside the problem's namespaces and `open`s (see
   trace_profile.lean). -/
elab "agent_tactic_heartbeats " n:num t:tactic : tactic => do
  let start ← _root_.IO.getNumHeartbeats
  if n.getNat == 0 then
    _root_.Lean.Elab.Tactic.evalTactic t
  else
    _root_.withTheReader _root_.Lean.Core.Context
      (fun ctx => { ctx with maxHeartbeats := n.getNat * 1000, initHeartbeats := start }) do
      _root_.Lean.Elab.Tactic.evalTactic t
  let finish ← _root_.IO.getNumHeartbeats
  _root_.Lean.logInfo m!"AGENT_TACTIC_HB {(finish - start) / 1000}"
