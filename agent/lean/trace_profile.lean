/- Instrumentation used only by the hotspots profile (trace_profile.py), never included in submitted proofs.
   Compiles a declaration once with Lean's own trace profiler counting heartbeats (trace.profiler +
   trace.profiler.useHeartbeats) and reports the trace tree compactly instead of as trace messages: every tactic node
   (class Elab.step, header = the tactic's syntax) and the top of the tree, one line each:
   depth TAB class TAB raw heartbeats TAB tag TAB trace nodes in its subtree (any class) TAB text (newlines as ␤).
   The first line is the total heartbeats of the same compile, measured over the same window as metrics.lean.
   Names: the helper is elaborated after the problem's context, inside its namespaces and `open`s, where a short name
   can mean something else (inside `namespace List`, `get` is `List.get`; CCS opens `Act.Co`, which has a
   constructor `nc`). So every global name is written from the root (`_root_.Lean.logInfo`), constructors are
   written with a dot (`.some`), and every pattern variable carries the agent prefix. -/
/-- Walks one trace message; returns the printed lines and the number of trace nodes walked (all classes). -/
private meta partial def agentTraceWalk (ctx? : _root_.Option _root_.Lean.MessageDataContext)
    (nc? : _root_.Option _root_.Lean.NamingContext) (depth : _root_.Nat) (inStep : _root_.Bool)
    (out : _root_.Array _root_.String) :
    _root_.Lean.MessageData → _root_.IO (_root_.Array _root_.String × _root_.Nat)
  | .withContext agentCtx agentMsg => agentTraceWalk (.some agentCtx) nc? depth inStep out agentMsg
  | .withNamingContext agentNc agentMsg => agentTraceWalk ctx? (.some agentNc) depth inStep out agentMsg
  | .tagged _ agentMsg => agentTraceWalk ctx? nc? depth inStep out agentMsg
  | .nest _ agentMsg => agentTraceWalk ctx? nc? depth inStep out agentMsg
  | .group agentMsg => agentTraceWalk ctx? nc? depth inStep out agentMsg
  | .compose agentFirst agentSecond => do
      let (agentOut, agentCount) ← agentTraceWalk ctx? nc? depth inStep out agentFirst
      let (agentOut', agentCount') ← agentTraceWalk ctx? nc? depth inStep agentOut agentSecond
      return (agentOut', agentCount + agentCount')
  | .trace agentData agentHeader agentChildren => do
      let isStep := agentData.cls == `Elab.step
      let keep := !agentData.cls.isAnonymous && (isStep || (!inStep && depth < 6))
      let mut out := out
      let index := out.size
      let mut line := ""
      if keep then
        let mut text := ""
        if isStep then
          let mut m := agentHeader
          if let .some agentCtx := ctx? then m := .withContext agentCtx m
          if let .some agentNc := nc? then m := .withNamingContext agentNc m
          text := ((← m.toString).replace "\n" "␤").replace "\t" " "
        line := s!"{depth}\t{agentData.cls}\t{agentData.stopTime - agentData.startTime}\t{agentData.tag}\t"
        out := out.push ""
        line := line ++ "{NODES}\t" ++ text
      let depth' := if keep then depth + 1 else depth
      let mut count := if agentData.cls.isAnonymous then 0 else 1
      for c in agentChildren do
        let (agentOut, agentCount) ← agentTraceWalk ctx? nc? depth' (inStep || isStep) out c
        out := agentOut
        count := count + agentCount
      if keep then
        out := out.set! index (line.replace "{NODES}" (_root_.ToString.toString count))
      return (out, count)
  | _ => return (out, 0)

elab "#agent_trace_profile " threshold:num " in" ppLine cmd:command : command => do
  let before := (← _root_.MonadState.get).messages.unreported.size
  let start ← _root_.IO.getNumHeartbeats
  _root_.Lean.Elab.Command.elabCommand (← `(command| set_option Elab.async false in
    set_option maxHeartbeats 0 in
    set_option trace.profiler true in
    set_option trace.profiler.useHeartbeats true in
    set_option trace.profiler.threshold $threshold in $cmd))
  let finish ← _root_.IO.getNumHeartbeats
  let mut lines : _root_.Array _root_.String := #[]
  let mut kept : _root_.Lean.PersistentArray _root_.Lean.Message := {}
  let mut index := 0
  for msg in (← _root_.MonadState.get).messages.unreported do
    if index ≥ before && msg.data.hasTag (· == `trace) then
      lines := (← agentTraceWalk .none .none 0 false lines msg.data).1
    else
      kept := kept.push msg
    index := index + 1
  _root_.modify fun s => { s with messages := { s.messages with unreported := kept } }
  _root_.Lean.logInfo m!"AGENT_TRACE_PROFILE {(finish - start) / 1000}\n{"\n".intercalate lines.toList}"
