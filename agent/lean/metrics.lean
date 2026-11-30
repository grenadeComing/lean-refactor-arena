/- Instrumentation used only by score_candidate, never included in submitted proofs. Names: the helper is elaborated
   after the problem's context, inside its namespaces and `open`s, where a short name can mean something else; so
   every global name is written from the root by its real name, not an exported alias (`_root_.Lean.MonadEnv.getEnv`;
   `_root_.Lean.getEnv` does not resolve), and every pattern variable carries the agent prefix (see
   trace_profile.lean). -/
private meta partial def agentSyntaxTokens : _root_.Lean.Syntax → _root_.Nat
  | .missing => 0
  | .atom _ agentText => if agentText.isEmpty then 0 else 1
  | .ident .. => 1
  | .node _ _ agentArgs => agentArgs.foldl (fun n arg => n + agentSyntaxTokens arg) 0

elab "#agent_measure " proof:str " in" ppLine cmd:command : command => do
  let parsed ← match _root_.Lean.Parser.runParserCategory (← _root_.Lean.MonadEnv.getEnv) `term proof.getString with
    | .ok agentStx => _root_.Pure.pure agentStx
    | .error agentError => throwError "{agentError}"
  let tokens := agentSyntaxTokens parsed
  let start ← _root_.IO.getNumHeartbeats
  _root_.Lean.Elab.Command.elabCommand (← `(command| set_option Elab.async false in
    set_option maxHeartbeats 0 in $cmd))
  let finish ← _root_.IO.getNumHeartbeats
  _root_.Lean.logInfo m!"AGENT_METRICS {tokens} {(finish - start) / 1000}"
