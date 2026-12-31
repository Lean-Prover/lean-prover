/-
ProverTool: the Lean side of `prover fill`, `check`, `disprove` and `shorten`.

Runs inside the project that owns the file, so it sees that project's own
definitions, notation and Lean version:

    lake env lean --run ProverTool.lean <request.json> <response.json>
    lake env lean --run ProverTool.lean --serve

The second form reads `<request.json>TAB<response.json>` lines and keeps the
imports loaded between requests. Requests and answers go through files: whatever
the project's own code prints cannot corrupt an answer. Nothing here is trusted: every edit the Python side
makes from these answers is compiled and audited again before it is kept.
-/
import Lean

open Lean Elab Meta

namespace ProverTool

/-! ### Elaborating a file -/

/-- One elaborated command. -/
structure Step where
  stx : Syntax
  /-- The byte where it starts. -/
  start : Nat
  /-- The state just before it: its own declarations do not exist yet. -/
  before : Command.State
  after : Command.State
  /-- After a syntax error the parser looks for the next command and reports nothing more. -/
  recovering : Bool := false

/-- Elaborate the single command that starts at byte `start`, unless it is the same as
`old?`. Proofs may go on in the background, see `Step.settled`. -/
def runCommand (inputCtx : Parser.InputContext) (start : Nat) (before : Command.State)
    (recovering := false) (old? : Option Step := none) : IO Step := do
  let scope := before.scopes.head!
  -- `Frontend.processCommand` would do both steps, but forget the syntax errors.
  let (stx, parserState, syntaxErrors) := Parser.parseCommand inputCtx
    { env := before.env, options := scope.opts, currNamespace := scope.currNamespace, openDecls := scope.openDecls }
    { pos := ⟨start⟩, recovering } {}
  if let some old := old? then
    if old.start == start && stx.eqWithInfo old.stx then return old
  let clean := { before with messages := {}, infoState := { enabled := true }, snapshotTasks := #[] }
  let (_, s) ← ((Frontend.elabCommandAtFrontend stx).run { inputCtx }).run
    { commandState := clean, parserState, cmdPos := ⟨start⟩ }
  let after := { s.commandState with messages := syntaxErrors ++ s.commandState.messages }
  return { stx, start, before, after, recovering := parserState.recovering }

/-- Wait for what a command has left running, and take in what it reports. -/
def Step.settled (step : Step) : Step :=
  let late : Language.SnapshotTree := { element := { diagnostics := .empty }, children := step.after.snapshotTasks }
  { step with after := { step.after with
    messages := late.getAll.foldl (init := step.after.messages) (· ++ ·.diagnostics.msgLog)
    infoState := step.after.infoState.substituteLazy.get
    snapshotTasks := #[] } }

/-- The state after the imports of a file, kept for the next file with the same. -/
structure Loaded where
  header : String
  options : String
  state : Command.State
  /-- The last file that was elaborated. -/
  name : String := ""
  input : String := ""
  steps : Array Step := #[]

abbrev Cache := IO.Ref (Option Loaded)

/-- Elaborate the header. Returns the state after the imports, and where the
first command starts. One process can load only one set of imports. -/
unsafe def start (cache : Cache) (input : String) (inputCtx : Parser.InputContext) (opts : Options) :
    IO (Command.State × Nat) := do
  let (header, parserState, messages) ← Parser.parseHeader inputCtx
  let first := parserState.pos.byteIdx
  let text := String.fromUTF8! (input.toUTF8.extract 0 first)
  -- As `lean` does. Without this it even rejects some files that it accepts.
  let opts := Elab.async.setIfNotSet opts true
  let options := toString opts
  if let some loaded ← cache.get then
    if loaded.header == text && loaded.options == options then return (loaded.state, first)
    throw <| .userError "other imports"
  enableInitializersExecution
  let (env, messages) ← processHeader header opts messages inputCtx (mainModule := `ProverTarget)
  let state := Command.mkState env messages opts
  unless messages.hasErrors do cache.set (some { header := text, options, state })
  return (state, first)

/-- Where the next command starts, or none at the end of the file. -/
def Step.next? (step : Step) (current : Nat) : Option Nat :=
  if Parser.isTerminalCommand step.stx then none
  else match step.stx.getTailInfo? with
    | some (.original (trailing := t) ..) => some (max t.stopPos.byteIdx current)
    | _ => step.stx.getTailPos?.map (max ·.byteIdx current)

/-- The first byte in which two texts differ. -/
def firstDifference (a b : String) : Nat := Id.run do
  let (a, b) := (a.toUTF8, b.toUTF8)
  let mut i := 0
  while i < a.size && i < b.size && a.get! i == b.get! i do i := i + 1
  return i

/-- Elaborate a whole file the way `lean` does, one command at a time. When it is the
last file with a change, everything above the change is taken over. -/
unsafe def elaborate (cache : Cache) (input fileName : String) (opts : Options) :
    IO (Array Step × MessageLog) := do
  let inputCtx := Parser.mkInputContext input fileName
  let (state, first) ← start cache input inputCtx opts
  if state.messages.hasErrors then return (#[], state.messages)
  let mut old := #[]
  if let some last ← cache.get then
    if last.name == fileName then
      let same := firstDifference last.input input
      old := last.steps.filter (·.start ≤ same)
  let mut state := state
  let mut pos := first
  let mut steps := #[]
  let mut recovering := false
  repeat
    -- A change can alter how the two commands before it are read: read those again
    -- (Lean's Note [Incremental Parsing]).
    let i := steps.size
    let step ← if h : i + 3 < old.size then pure old[i] else runCommand inputCtx pos state recovering old[i]?
    unless i + 3 < old.size || (old[i]?.map (·.stx.eqWithInfo step.stx)).getD false do old := #[]
    recovering := step.recovering
    steps := steps.push step
    state := step.after
    let some next := step.next? pos | break
    if next ≤ pos && !step.stx.isMissing then break
    pos := next
  let settled := steps.map Step.settled
  cache.modify (·.map ({ · with name := fileName, input, steps := settled }))
  return (settled, settled.foldl (init := state.messages) (· ++ ·.after.messages))

/-- Options given as `name = value` strings, typed by their declaration. -/
def parseOptions (json : Json) : IO Options := do
  let mut opts : Options := {}
  if let .ok fields := json.getObj? then
    for (name, value) in fields.toList do
      let value ← match value with
        | .bool b => pure (DataValue.ofBool b)
        | .num n => pure (DataValue.ofNat n.mantissa.toNat)
        | .str s => pure (DataValue.ofString s)
        | _ => continue
      opts := opts.insert name.toName value
  return opts

/-! ### Messages -/

def severity : MessageSeverity → String
  | .error => "error" | .warning => "warning" | .information => "info"

def messagesJson (log : MessageLog) : IO Json := do
  let mut out := #[]
  for m in log.toArray do
    unless m.isSilent do
      out := out.push <| Json.mkObj [
        ("severity", severity m.severity), ("line", m.pos.line), ("col", m.pos.column),
        ("text", ← m.data.toString)]
  return .arr out

/-- Is `name` what the user means by `short`: the full name or its last part? -/
def named (name : Name) (short : String) : Bool :=
  name.toString == short || name.toString.endsWith s!".{short}"

/-- Generated by Lean: `foo.match_1`, `foo._proof_2` and so on. -/
def isHelper (name : Name) : Bool := (privateToUserName name).isInternalDetail

/-! ### Goals -/

/-- A goal together with the context needed to run tactics on it. -/
structure Goal where
  ctx : ContextInfo
  /-- The environment before the declaration that contains the goal. -/
  before : Environment
  /-- Produces the goal's metavariable inside `ctx`. -/
  open' : MetaM MVarId

/-- Run `x` with a fresh allowance of `heartbeats` thousand heartbeats. It stops
soon after `stop` is set. -/
def bounded (heartbeats : Nat) (stop : Option IO.CancelToken) (x : MetaM α) : MetaM α := do
  let now ← IO.getNumHeartbeats
  withTheReader Core.Context (fun c => { c with
    initHeartbeats := now, maxHeartbeats := heartbeats * 1000, cancelTk? := stop }) x

/-- Run `x` on the goal. Nothing it does outlives the call. -/
def Goal.run (goal : Goal) (heartbeats : Nat) (x : MVarId → MetaM α)
    (stop : Option IO.CancelToken := none) : IO α :=
  -- Whatever a tactic adds to the environment is checked at once, and may have any name.
  let ctx := { goal.ctx with env := goal.ctx.env.unlockAsync, options := Elab.async.set goal.ctx.options false }
  ctx.runMetaM {} <| bounded heartbeats stop do
    let g ← goal.open'
    g.withContext (x g)

/-- Run `x`, giving up after `seconds` or when `stop` is set. Heartbeats do not
count time spent in the kernel, so a clock is needed as well. The token handed to
`x` ends work nobody waits for any more. -/
def within (seconds : Nat) (stop : Option IO.CancelToken) (x : IO.CancelToken → IO α) :
    IO (Option α) := do
  let token ← IO.CancelToken.new
  let task ← IO.asTask (x token) .dedicated
  let deadline := (← IO.monoMsNow) + seconds * 1000
  while !(← IO.hasFinished task) do
    let stopped ← (stop.map (·.isSet)).getD (pure false)
    if stopped || (← IO.monoMsNow) > deadline then
      token.set
      return none
    IO.sleep 2
  return some (← IO.ofExcept task.get)

/-- Constants that exist only because of the declaration around the goal. Lean's
own helpers, such as `foo.match_1`, are fine to use. -/
def Goal.circular (goal : Goal) (e : Expr) : Bool :=
  e.getUsedConstants.any fun c => !goal.before.contains c && !isHelper c

/-- Hide the unfinished declaration itself, when the goal does not need helpers
made for it: otherwise `exact?` happily proves a theorem by citing it. -/
def Goal.outside (goal : Goal) : IO Goal := do
  try
    let independent ← goal.run 50000 fun g => do
      let known (e : Expr) : MetaM Bool :=
        return (← instantiateMVars e).getUsedConstants.all goal.before.contains
      let mut ok ← known (← g.getType)
      for d in ← getLCtx do
        ok := ok && (← known d.type) && (← (d.value?.map known).getD (pure true))
      return ok
    return if independent then { goal with ctx := { goal.ctx with env := goal.before } } else goal
  catch _ => return goal

def Goal.pretty (goal : Goal) : IO String := do
  try
    goal.run 50000 fun g => return (← ppGoal g).pretty 100
  catch _ => return ""

def Goal.isProof (goal : Goal) : IO Bool := do
  try
    goal.run 50000 fun g => do isProp (← instantiateMVars (← g.getType))
  catch _ => return false

/-! ### What a statement is about -/

/-- What statements are built from: the constants and numbers in them, one by one,
without instances and without the types that Lean fills in. Two statements with
the same parts, each as often as in the other, say nearly the same. -/
structure Parts where
  /-- For each constant, which of its arguments are left out. -/
  hidden : Std.HashMap Name (Array Bool) := {}
  shown : Std.HashMap Name String := {}
  found : Array String := #[]
  /-- Very large statements are not read to the end. -/
  fuel : Nat := 0

namespace Parts

def hiddenArguments (env : Environment) (name : Name) : Array Bool := Id.run do
  let some info := env.find? name | return #[]
  let mut type := info.type
  let mut out := #[]
  while type.isForall do
    let bi := type.bindingInfo!
    let kind := type.bindingDomain!
    let isType := kind.isSort || (kind.isAppOfArity ``outParam 1 && kind.appArg!.isSort)
    out := out.push (bi.isInstImplicit || (isType && !bi.isExplicit))
    type := type.bindingBody!
  return out

/-- `a ≥ b` says `b ≤ a`. -/
def word (name : Name) : String :=
  if name == ``GE.ge then "LE.le" else if name == ``GT.gt then "LT.lt"
  else (name.toString (escape := false)).replace " " "_"

def constant (name : Name) (s : Parts) : Parts :=
  match s.shown[name]? with
  | some text => { s with found := s.found.push text }
  | none =>
    let text := word name
    { s with found := s.found.push text, shown := s.shown.insert name text }

partial def read (env : Environment) (e : Expr) (s : Parts) : Parts := Id.run do
  if s.fuel == 0 then return s
  let mut s := { s with fuel := s.fuel - 1 }
  match e with
  | .const name _ => return constant name s
  | .app .. =>
    let args := e.getAppArgs
    let f := e.getAppFn
    let .const name _ := f
      | s := read env f s
        for a in args do s := read env a s
        return s
    if name == ``OfNat.ofNat then
      if let .lit (.natVal v) := args.getD 1 f then
        return { s with found := s.found.push (toString v) }
    s := constant name s
    let mut hidden := s.hidden.getD name #[]
    if hidden.isEmpty then
      hidden := hiddenArguments env name
      s := { s with hidden := s.hidden.insert name hidden }
    for h : i in [0:args.size] do
      unless hidden.getD i false do s := read env args[i] s
    return s
  | .lam _ d b _ | .letE _ d _ b _ => return read env b (read env d s)
  | .forallE _ d b bi => return read env b (if bi.isInstImplicit then s else read env d s)
  | .lit (.natVal v) => return { s with found := s.found.push (toString v) }
  | .mdata _ b | .proj _ _ b => return read env b s
  | _ => return s

/-- The parts of one expression. -/
def of (env : Environment) (e : Expr) (s : Parts) : Array String × Parts :=
  let s := read env e { s with found := #[], fuel := 600 }
  (s.found, s)

/-- The parts of what a theorem says, and of what it takes for granted. -/
def ofTheorem (env : Environment) (type : Expr) (s : Parts) : (Array String × Array String) × Parts := Id.run do
  let mut type := type
  let mut s := { s with found := #[], fuel := 600 }
  while type.isForall do
    unless type.bindingInfo!.isInstImplicit do s := read env type.bindingDomain! s
    type := type.bindingBody!
  let given := s.found
  let (says, s') := of env type s
  return ((says, given), s')

end Parts

/-- Theorems that are in every other proof and say nothing about what it is about. -/
def everywhere : NameSet := [``Eq.mpr, ``Eq.mp, ``Eq.trans, ``Eq.symm, ``Eq.refl, ``Eq.ndrec, ``rfl, ``id, ``congr, ``congrArg, ``congrFun,
  `congr_arg, `congr_fun, ``funext, ``propext, ``implies_congr, ``forall_congr, ``implies_true, ``forall_const, ``of_eq_true, ``eq_true, ``eq_false,
  ``eq_self, ``ne_eq, ``ge_iff_le, ``gt_iff_lt, ``eq_of_heq, ``HEq.refl, ``Iff.refl, ``Iff.rfl, ``Iff.mp, ``Iff.mpr, ``iff_self, ``and_self,
  ``and_true, ``true_and, ``True.intro, ``And.intro, ``absurd, ``False.elim, ``not_false_eq_true, ``of_decide_eq_true].foldl (·.insert ·) {}

/-- The theorems that a proof cites, also in the pieces that Lean split off from it. -/
partial def cites (env : Environment) (info : ConstantInfo) : Array Name := Id.run do
  let mut seen : NameSet := {}
  let mut todo := ((info.value? (allowOpaque := true)).map (·.getUsedConstants)).getD #[]
  let mut found := #[]
  while !todo.isEmpty do
    let name := todo.back!
    todo := todo.pop
    if seen.contains name || everywhere.contains name then continue
    seen := seen.insert name
    if let some (.thmInfo cited) := env.find? name then if !Meta.isInstanceCore env name then
      if name.isInternalDetail then todo := todo ++ cited.value.getUsedConstants
      else found := found.push name
  return found

def listed (names : Array Name) : String := " ".intercalate (names.map fun n => (privateToUserName n).toString).toList

/-- The theorems that a file states: the name, the place after it, the parts of what it
says and takes for granted, and what its proof cites. -/
def stated (steps : Array Step) : Array Json := Id.run do
  let some last := steps.back? | return #[]
  let env := last.after.env
  let mut s : Parts := {}
  let mut out := #[]
  for step in steps do
    let some stop := step.stx.getTailPos? | continue
    let before := step.before.env
    let new := step.after.env.constants.foldStage2 (s := (#[] : Array ConstantInfo)) fun new name info =>
      if !(info matches .thmInfo _) || isHelper name || before.contains name then new else new.push info
    for info in new do
      let ((says, given), s') := Parts.ofTheorem env info.type s
      s := s'
      out := out.push <| Lean.toJson #[(privateToUserName info.name).toString, toString stop.byteIdx,
        " ".intercalate says.toList, " ".intercalate given.toList, listed (cites env info)]
  return out

/-- The parts of a goal, as `Parts.ofTheorem` would give them for a theorem that states it. -/
def Goal.parts (goal : Goal) : IO Json := do
  try
    goal.run 50000 fun g => do
      let (_, g) ← g.intros
      g.withContext do
        let env ← getEnv
        let (says, s) := Parts.of env (← instantiateMVars (← g.getType)).consumeMData {}
        let mut given := #[]
        let mut s := s
        for d in ← getLCtx do
          unless d.isImplementationDetail || d.binderInfo.isInstImplicit do
            let (more, s') := Parts.of env (← instantiateMVars d.type) s
            given := given ++ more
            s := s'
        return Lean.toJson #[says, given]
  catch _ => return Json.null

/-! ### What a goal rests on -/

structure Own where
  seen : NameSet := {}
  /-- With the module, and the lines where it stands there. -/
  found : Array (Name × Name × Nat × Nat) := #[]
  /-- Those that `simp` can unfold. -/
  formulas : Array Name := #[]

/-- Collects definitions that `names` rest on, each after those it uses: from
modules below `roots`, and from the file itself. -/
partial def Own.collect (env : Environment) (roots : Array Name) (names : Array Name) : StateM Own Unit := do
  for name in names do
    let module := (env.getModuleIdxFor? name).bind fun i => env.header.moduleNames[i.toNat]?
    if let some module := module then
      unless roots.contains module.getRoot do continue
    -- A field or a constructor is shown with its type.
    let name := match env.find? name with
      | some (.ctorInfo v) => v.induct
      | some (.recInfo v) => v.getMajorInduct
      | _ => match env.getProjectionFnInfo? name with
        | some p => p.ctorName.getPrefix
        | none => name
    if (← get).seen.contains name then continue
    modify fun s => { s with seen := s.seen.insert name }
    let some info := env.find? name | continue
    let inside := match info with
      | .defnInfo v => v.value.getUsedConstants
      | .inductInfo v => (v.ctors.toArray.filterMap env.find?).flatMap (·.type.getUsedConstants)
      | _ => #[]
    collect env roots (info.type.getUsedConstants ++ inside)
    if info matches .defnInfo _ then
      unless isHelper name || isPrivateName name && module.isSome || Meta.isInstanceCore env name do
        modify fun s => { s with formulas := s.formulas.push (privateToUserName name) }
    let some module := module | continue
    if let some range := declRangeExt.find? env name (level := .server) <|> declRangeExt.find? env name then
      modify fun s => { s with found := s.found.push (name, module, range.range.pos.line, range.range.endPos.line) }

/-- The project's own definitions that a goal rests on, and which of them can be unfolded. -/
def Goal.own (goal : Goal) (roots : Array Name) : IO Json := do
  try
    goal.run 50000 fun g => g.withContext do
      let mut names := (← instantiateMVars (← g.getType)).getUsedConstants
      for d in ← getLCtx do
        unless d.isImplementationDetail do names := names ++ (← instantiateMVars d.type).getUsedConstants
      let (_, own) := (Own.collect (← getEnv) roots names).run {}
      return Json.mkObj [
        ("places", Lean.toJson (own.found.map fun (name, module, first, last) =>
          Json.arr #[toString (privateToUserName name), toString module, first, last])),
        ("formulas", Lean.toJson (own.formulas.map toString))]
  catch _ => return .mkObj []

/-! ### Trying tactics -/

structure Attempt where
  tactic : String
  ok : Bool
  /-- Closes the goal, but only by using `sorry` for smaller steps. -/
  sketch : Bool := false
  /-- What remains when the tactic ran without closing the goal. -/
  goals : Array String := #[]
  error : String := ""
  /-- Raw text of "Try this" messages. -/
  suggestions : Array String := #[]

def Attempt.toJson (a : Attempt) : Json := Json.mkObj [
  ("tactic", a.tactic), ("ok", a.ok), ("sketch", a.sketch), ("goals", Lean.toJson a.goals),
  ("error", a.error), ("suggestions", Lean.toJson a.suggestions)]

/-- A tactic block as one tactic. Line 1 of `src` is line 2 here. -/
def wrap (src : String) : String := s!"(\n{src}\n)"

def parseTactics (env : Environment) (src : String) : Except String Syntax :=
  Parser.runParserCategory env `tactic (wrap src)

inductive Outcome where
  | proved | sketched | failed

/-- Run tactic syntax on `g` and look at the proof it leaves. -/
def runOn (g : MVarId) (stx : Syntax) : MetaM (Outcome × List MVarId) := do
  let (rest, _) ← Lean.Elab.runTactic g stx
  if !rest.isEmpty || (← Core.getMessageLog).hasErrors then return (.failed, rest)
  let proof ← instantiateMVars (.mvar g)
  if proof.hasMVar then return (.failed, [])
  return (if proof.hasSorry then .sketched else .proved, [])

/-- Limits for one attempt (thousands of heartbeats, and seconds), how many
attempts may run at once, and the seconds after which no new one is started. -/
structure Limits where
  heartbeats : Nat
  seconds : Nat
  jobs : Nat := 1
  total : Nat := 1000000
  /-- In millions of heartbeats, for all threads together. 0: no limit. -/
  work : Nat := 0

/-- Try one tactic block on a copy of the goal. Never throws. -/
def Goal.attempt (goal : Goal) (limits : Limits) (src : String)
    (stop : Option IO.CancelToken := none) : IO Attempt := do
  let some result ← within limits.seconds stop (go limits.heartbeats)
    | return { tactic := src, ok := false, error := s!"no answer within {limits.seconds} s" }
  return result
where go (heartbeats : Nat) (token : IO.CancelToken) : IO Attempt := do
  try
    goal.run heartbeats (stop := some token) fun g => withTheReader Core.Context
        (fun c => { c with fileMap := .ofString (wrap src), fileName := "tactic" }) do
      match parseTactics (← getEnv) src with
      | .error e => return { tactic := src, ok := false, error := e }
      | .ok stx =>
        -- Timeouts and recursion limits are "runtime" exceptions: an ordinary
        -- `try` lets them through, and one slow tactic would end the search.
        tryCatchRuntimeEx
          (do
            let (outcome, rest) ← runOn g stx
            let messages := (← Core.getMessageLog).toArray
            let mut suggestions := #[]
            let mut error := ""
            for m in messages do
              let text ← m.data.toString
              if m.severity == .error then
                error := error ++ s!"line {m.pos.line - 1}: {text}\n"
              else if text.startsWith "Try this" then
                suggestions := suggestions.push text
            let goals ← rest.toArray.mapM fun g => return (← ppGoal g).pretty 100
            if goal.circular (← instantiateMVars (.mvar g)) then
              return { tactic := src, ok := false
                       error := "this proof uses the theorem it is meant to prove", goals }
            return { tactic := src, ok := outcome matches .proved
                     sketch := outcome matches .sketched, goals, error, suggestions })
          (fun e => return { tactic := src, ok := false, error := ← e.toMessageData.toString })
  catch e => return { tactic := src, ok := false, error := toString e }

/-- Run `attempt` on the tactics, `limits.jobs` at a time, until one works. Also
returns the milliseconds each took. When several work, the first in the list
wins: the list goes from readable to heavy. -/
def firstThatWorks (limits : Limits) (tactics : Array String)
    (attempt : IO.CancelToken → String → IO Attempt) :
    IO (Option Attempt × Array (String × Nat)) := do
  let stop ← IO.CancelToken.new
  let start ← IO.monoMsNow
  let mut times := #[]
  let mut waiting := tactics.toList
  let mut running : Array (String × Nat × Task (Except IO.Error Attempt)) := #[]
  let mut found : Option (Nat × Attempt) := none
  repeat
    let now ← IO.monoMsNow
    -- Give tactics earlier in the list a moment to beat the one that finished.
    if let some (since, best) := found then
      if running.isEmpty || now > since + 300 then
        stop.set
        return (some best, times)
    if found.isNone && now < start + limits.total * 1000 then
      while running.size < limits.jobs do
        let next :: rest := waiting | break
        waiting := rest
        running := running.push (next, now, ← IO.asTask (attempt stop next) .dedicated)
    if running.isEmpty then break
    let mut still := #[]
    for (tactic, began, task) in running do
      if ← IO.hasFinished task then
        times := times.push (tactic, (← IO.monoMsNow) - began)
        if let .ok a := task.get then
          if a.ok then
            let earlier := (found.map fun (_, b) =>
              tactics.idxOf tactic < tactics.idxOf b.tactic).getD true
            if earlier then found := some ((found.map (·.1)).getD now, a)
      else still := still.push (tactic, began, task)
    running := still
    IO.sleep 2
  return (found.map (·.2), times)

/-- Tactics that find contradictions among hypotheses. -/
def contradictionTactics : Array String :=
  #["contradiction", "omega", "simp_all", "norm_num at *", "linarith", "grind", "nlinarith"]

/-- Do the assumptions of a goal contradict each other? Then it is true, but says
nothing. Returns the tactic that finds the contradiction. -/
def Goal.vacuous (goal : Goal) (limits : Limits) : IO (Option String) := do
  let statesFalse ← try
      goal.run 50000 fun g => do
        let (_, g) ← g.intros
        g.withContext do return (← instantiateMVars (← g.getType)).consumeMData.isConstOf ``False
    catch _ => pure true
  if statesFalse then return none
  let (found, _) ← firstThatWorks limits contradictionTactics fun stop t => do
    return { ← goal.attempt limits s!"intros\nexfalso\n{t}" stop with tactic := t }
  return found.map (·.tactic)

/-! ### Finding `sorry` -/

/-- One `sorry` written in the source. -/
structure Site where
  start : Nat
  stop : Nat
  isTactic : Bool
  decl : Name
  goals : Array Goal

def isSorryTactic (stx : Syntax) : Bool :=
  stx.getKind == `Lean.Parser.Tactic.tacticSorry

def isSorryTerm (stx : Syntax) : Bool :=
  stx.getKind == ``Lean.Parser.Term.sorry

/-- The byte range of syntax the user wrote (not text produced by a macro). -/
def sourceRange? (stx : Syntax) : Option (Nat × Nat) :=
  match stx.getHeadInfo, stx.getRange? (canonicalOnly := true) with
  | .original .., some r => some (r.start.byteIdx, r.stop.byteIdx)
  | _, _ => none

/-- Every `sorry` in a command, in source order, with the goals it stands for. -/
def findSites (step : Step) : Array Site := Id.run do
  let before := step.before.env
  let mut sites : Array Site := #[]
  for tree in step.after.infoState.trees do
    sites := tree.foldInfo (init := sites) fun ctx info sites =>
      let add (stx : Syntax) (isTactic : Bool) (goals : Array Goal) : Array Site :=
        match sourceRange? stx with
        | none => sites
        | some (start, stop) =>
          match sites.findIdx? (fun s => s.start == start && s.stop == stop) with
          -- `sorry` as a tactic is a macro for `exact sorry`: the term inside
          -- it has the same range. The tactic is reported first and wins.
          | some i => sites.modify i fun s =>
              if s.isTactic == isTactic then { s with goals := s.goals ++ goals } else s
          | none => sites.push
              { start, stop, isTactic, goals, decl := ctx.parentDecl?.getD .anonymous }
      match info with
      | .ofTacticInfo i =>
        if isSorryTactic i.stx then
          let ctx := { ctx with mctx := i.mctxBefore }
          add i.stx true (i.goalsBefore.toArray.map fun g => { ctx, before, open' := pure g })
        else sites
      | .ofTermInfo i =>
        if isSorryTerm i.stx then
          match i.expectedType? with
          | none => add i.stx false #[]
          | some type => add i.stx false #[{ ctx, before, open' := do
              let insts ← withLCtx i.lctx {} do
                (← getLCtx).foldlM (init := #[]) fun insts d => do
                  match (← isClass? d.type) with
                  | some className => return insts.push { className, fvar := d.toExpr }
                  | none => return insts
              withLCtx i.lctx insts do
                return (← mkFreshExprSyntheticOpaqueMVar (← instantiateMVars type)).mvarId! }]
        else sites
      | _ => sites
  return sites.qsort fun a b => a.start < b.start

/-! ### Counterexamples -/

/-- A checked refutation of a statement. -/
structure Refutation where
  /-- What each variable was set to, in order. -/
  values : Array (String × String)
  /-- A term proving the negation. -/
  proof : String
  /-- What is refuted, as text; empty if Lean could not read that text back. -/
  statement : String := ""

/-- Terms worth trying for a variable, simplest first. Only those that make
sense at the variable's type are used, so one list serves every type. -/
def sampleTexts : List String :=
  ["0", "1", "2", "(-1)", "3", "4", "(-2)", "(1/2)", "5", "true", "false", "True", "False",
   "()", "[]", "[0]", "[1, 0]", "none", "(some 0)", "(0, 1)", "∅", "{0}", "{0, 1}",
   "id", "(fun _ => 0)", "(fun x => x + 1)", "(fun _ => true)", "(fun _ => False)",
   "Bool", "Nat", "Unit", "Empty", "\"\"", "\"a\""]

structure RefuteState where
  /-- Statements we may still test. -/
  fuel : Nat
  samples : Std.HashMap Expr (Array (String × Expr)) := {}

abbrev RefuteM := StateRefT RefuteState TermElabM

/-- Elaborate `text` at `type`; none when it does not fit. -/
def elabSample? (text : String) (type : Expr) : TermElabM (Option Expr) := do
  let .ok stx := Parser.runParserCategory (← getEnv) `term text | return none
  observing? <| Term.withoutErrToSorry do
    let e ← Term.elabTermEnsuringType stx type
    Term.synthesizeSyntheticMVarsNoPostponing
    let e ← instantiateMVars e
    if e.hasMVar || e.hasSorry then throwError "incomplete" else return e

/-- A closed statement as text that Lean reads back as the same statement. -/
def written? (statement : Expr) : TermElabM (Option String) := do
  for detailed in [false, true] do
    let options (o : Options) : Options := if detailed then
      (o.setBool `pp.numericTypes true).setBool `pp.coercions.types true else o
    let text := (← withOptions options (ppExpr statement)).pretty (width := 100)
    if let some e ← elabSample? text (mkSort .zero) then
      if ← withReducibleAndInstances (isDefEq e statement) then return some text
  return none

/-- Does `tactic` prove `p`? Leaves no trace either way. -/
def provable (p : Expr) (tactic : String) : MetaM Bool := do
  let .ok stx := parseTactics (← getEnv) tactic | return false
  let saved ← saveState
  let ok ← tryCatchRuntimeEx
    (do return (← runOn (← mkFreshExprSyntheticOpaqueMVar p).mvarId! stx).1 matches .proved)
    (fun _ => pure false)
  saved.restore
  return ok

/-- The sample terms that elaborate at `type`. -/
def samplesFor (type : Expr) (limit : Nat) : RefuteM (Array (String × Expr)) := do
  if let some found := (← get).samples[type]? then return found
  let whole := (← whnfR type).isConstOf ``Nat || (← whnfR type).isConstOf ``Int
  let texts := if whole then sampleTexts.filter (· != "(1/2)") else sampleTexts
  -- A lone counting variable is cheap to test much further out.
  let texts := if whole && limit > 8 then
      texts ++ ((List.range limit).filter (· > 3)).map toString else texts
  let mut found := #[]
  for text in texts do
    if let some e ← elabSample? text type then found := found.push (text, e)
  modify fun s => { s with samples := s.samples.insert type found }
  return found

/-- Decide a closed proposition. Returns the verdict and the tactic behind it. -/
def verdict? (p : Expr) : RefuteM (Option (Bool × String)) := do
  if (← get).fuel == 0 then return none
  modify fun s => { s with fuel := s.fuel - 1 }
  if p.hasFVar || p.hasMVar then return none
  if let some inst ← synthInstance? (mkApp (mkConst ``Decidable) p) then
    let decided := mkApp2 (mkConst ``Decidable.decide) p inst
    if let .ok value := Kernel.whnf (← getEnv) {} decided then
      if value.isConstOf ``Bool.true then return some (true, "decide")
      if value.isConstOf ``Bool.false then return some (false, "decide")
  -- Not computable (real numbers, for example): fall back to automation.
  for (goal, answer) in [(p, true), (mkNot p, false)] do
    for tactic in ["norm_num", "simp", "omega"] do
      if ← provable goal tactic then return some (answer, tactic)
  return none

/-- Depth-first search for values under which every hypothesis holds and the
conclusion fails, using the first `width` samples of each variable. `args` are
the arguments given to the statement so far. -/
partial def searchValues (type : Expr) (limit width : Nat) (args : Array String)
    (values : Array (String × String)) : RefuteM (Option Refutation) := do
  if (← get).fuel == 0 then return none
  match (← whnfCore type) with
  | .letE _ _ v b _ => searchValues (b.instantiate1 v) limit width args values
  | .forallE name t b bi =>
    if ← isProp t then
      -- A hypothesis. If it fails, this choice of values says nothing.
      let some (true, how) ← verdict? t | return none
      if b.hasLooseBVars then return none
      searchValues b limit width (args.push s!"(by {how})") values
    else if bi == .instImplicit then
      let some inst ← synthInstance? t | return none
      searchValues (b.instantiate1 inst) limit width (args.push "inferInstance") values
    else
      let shown := name.eraseMacroScopes.toString
      for (text, value) in (← samplesFor t limit).take width do
        if let some found ← searchValues (b.instantiate1 value) limit width (args.push text)
            (values.push (shown, text)) then return some found
      return none
  | conclusion =>
    let some (false, how) ← verdict? conclusion | return none
    let call := " ".intercalate ("@h" :: args.toList)
    return some { values, proof := s!"fun h => absurd ({call}) (by {how})" }

/-- How many variables (not hypotheses or instances) a statement binds. -/
def countVariables (type : Expr) : MetaM Nat :=
  forallTelescope type fun xs _ => do
    let mut n := 0
    for x in xs do
      let d ← x.fvarId!.getDecl
      if d.binderInfo != .instImplicit && !(← isProp d.type) then n := n + 1
    return n

/-- Try to show that a closed statement is false. The kernel has the last word:
a refutation it does not accept is never returned. -/
def refute (statement : Expr) (fuel : Nat) : TermElabM (Option Refutation) := do
  let params := (collectLevelParams {} statement).params
  let statement := statement.instantiateLevelParams params.toList (params.toList.map fun _ => .zero)
  let limit := if (← countVariables statement) ≤ 1 then 60 else 0
  -- Few values for every variable first, then more: with many variables a
  -- plain search would spend everything on the first one.
  let search : RefuteM (Option Refutation) := do
    for width in [2, 4, 100] do
      modify fun s => { s with fuel }
      if let some found ← searchValues statement limit width #[] #[] then return some found
    return none
  let some found ← search.run' { fuel } | return none
  let type := mkNot statement
  let some value ← elabSample? found.proof type | return none
  addDecl <| .thmDecl { name := `ProverTool.refutation, levelParams := [], type, value }
  let text ← tryCatchRuntimeEx (written? statement) fun _ => return none
  return some { found with statement := text.getD "" }

/-- The statement a goal stands for: its hypotheses become assumptions. -/
def closedStatement (g : MVarId) : MetaM Expr := g.withContext do
  let mut fvars := #[]
  for d in ← getLCtx do
    unless d.isImplementationDetail do fvars := fvars.push d.toExpr
  instantiateMVars (← mkForallFVars fvars (← instantiateMVars (← g.getType)))

def Goal.refute (goal : Goal) (limits : Limits) (fuel : Nat) : IO (Option Refutation) := do
  return (← within limits.seconds none go).join
where go (token : IO.CancelToken) : IO (Option Refutation) := do
  try
    goal.run limits.heartbeats (stop := some token) fun g => do
      let statement ← closedStatement g
      if statement.hasMVar || statement.hasSorry || statement.hasFVar then return none
      tryCatchRuntimeEx
        (withLCtx {} {} <| (ProverTool.refute statement fuel).run')
        (fun _ => return none)
  catch _ => return none

/-- What a goal claims, with its hypotheses, as one statement. -/
def Goal.statement (goal : Goal) (limits : Limits) : IO (Option String) := do
  return (← within limits.seconds none go).join
where go (token : IO.CancelToken) : IO (Option String) := do
  try
    goal.run limits.heartbeats (stop := some token) fun g => do
      let statement ← closedStatement g
      if statement.hasMVar || statement.hasSorry || statement.hasFVar then return none
      withLCtx {} {} (written? statement).run'
  catch _ => return none

def Refutation.toJson (r : Refutation) : Json := Json.mkObj [
  ("statement", r.statement), ("proof", r.proof),
  ("lean", if r.statement.isEmpty then .null else s!"example : ¬ ({r.statement}) :=\n  {r.proof}"),
  ("values", .arr (r.values.map fun (name, value) => .arr #[name, value]))]

/-! ### Inspecting a compiled module

The module is only *loaded*: its `.olean` is data, no code from it runs, and
none of its notation or extensions are active. -/

/-- Writes an expression out exactly, sharing repeated parts. Binder names and
metadata are left out, so only changes of meaning change the text. -/
structure Writer where
  ids : Std.HashMap Expr Nat := {}
  text : String := ""
  /-- Constants of the module itself that were mentioned. -/
  used : NameSet := {}
  /-- Generated helpers being written out right now. -/
  expanding : NameSet := {}

partial def write (env : Environment) (own : ModuleIdx) (e : Expr) : StateM Writer Nat := do
  if let some id := (← get).ids[e]? then return id
  let line ← match e with
    | .bvar i => pure s!"#{i}"
    | .fvar f => pure s!"f{f.name}"
    | .mvar m => pure s!"m{m.name}"
    | .sort u => pure s!"S {u}"
    | .const c us =>
      match env.getModuleIdxFor? c with
      | none => pure s!"C {c} {us} ?"
      | some home =>
        if home != own then
          pure s!"C {c} {us} {env.header.moduleNames[home.toNat]!}"
        else if isHelper c && !(← get).expanding.contains c then
          -- Helpers are named by their position in the file: compare what they
          -- are, not what they are called. Unsafe ones can refer to themselves.
          modify fun s => { s with expanding := s.expanding.insert c }
          let line ← match env.find? c with
            | some (.thmInfo t) => pure s!"proof {← write env own t.type}"
            | some info@(.defnInfo _) => pure s!"= {← write env own (info.instantiateValueLevelParams! us)}"
            | _ => pure s!"C {privateToUserName c} {us} ."
          modify fun s => { s with expanding := s.expanding.erase c }
          pure line
        else
          modify fun s => { s with used := s.used.insert c }
          pure s!"C {privateToUserName c} {us} ."
    | .app f a => pure s!"A {← write env own f} {← write env own a}"
    | .lam _ t b i => pure s!"L{repr i} {← write env own t} {← write env own b}"
    | .forallE _ t b i => pure s!"P{repr i} {← write env own t} {← write env own b}"
    | .letE _ t v b _ => pure s!"T {← write env own t} {← write env own v} {← write env own b}"
    | .lit (.natVal n) => pure s!"N{n}"
    | .lit (.strVal v) => pure s!"\"{v.quote}"
    | .mdata _ b => return ← write env own b
    | .proj n i b => pure s!"J {n} {i} {← write env own b}"
  modifyGet fun s =>
    let id := s.ids.size
    (id, { s with ids := s.ids.insert e id, text := s.text ++ line ++ "\n" })

/-- Every axiom reachable from `roots`, found by following each constant they
mention. `collectAxioms` is faster but believes a table stored in the compiled
file, and that table is written by the code being checked. -/
def reachableAxioms (env : Environment) (roots : Array Name) : Array Name := Id.run do
  let mut seen : Std.HashSet Name := {}
  let mut todo := roots
  let mut axioms := #[]
  while true do
    let some c := todo.back? | break
    todo := todo.pop
    if seen.contains c then continue
    seen := seen.insert c
    let some info := env.find? c | continue
    if let .axiomInfo _ := info then axioms := axioms.push c
    todo := todo ++ info.type.getUsedConstants
    match info with
    | .defnInfo v => todo := todo ++ v.value.getUsedConstants
    | .thmInfo v => todo := todo ++ v.value.getUsedConstants
    | .opaqueInfo v => todo := todo ++ v.value.getUsedConstants
    | .inductInfo v => todo := todo ++ v.ctors
    | _ => pure ()
  return axioms

def kindOf : ConstantInfo → String
  | .axiomInfo _ => "axiom" | .defnInfo _ => "def" | .thmInfo _ => "theorem"
  | .opaqueInfo _ => "opaque" | .quotInfo _ => "quot" | .inductInfo _ => "inductive"
  | .ctorInfo _ => "constructor" | .recInfo _ => "recursor"

local instance : MonadEnv (StateM Environment) := ⟨get, modify⟩

/-- Where a declaration was written; none for what Lean generated around it. -/
def lineOf (env : Environment) (name : Name) : Option Nat :=
  (declRangeExt.find? env name (level := .server) <|> declRangeExt.find? env name).map (·.selectionRange.pos.line)

/-- Does the author's own text for `name` contain `sorry`? Looks through the
helpers Lean split off, but not into other declarations. -/
partial def leavesGap (env : Environment) (name : Name) (seen : NameSet := {}) : Bool :=
  match env.find? name with
  | none => false
  | some info =>
    let values := match info with
      | .thmInfo v => #[v.type, v.value] | .defnInfo v => #[v.type, v.value]
      | .opaqueInfo v => #[v.type, v.value] | info => #[info.type]
    let seen := seen.insert name
    values.any fun e => e.hasSorry || e.getUsedConstants.any fun c =>
      isHelper c && !seen.contains c && env.getModuleIdxFor? c == env.getModuleIdxFor? name
        && leavesGap env c seen

def constantJson (env : Environment) (own : ModuleIdx) (negate : Bool) (info : ConstantInfo) : Json :=
  -- Universe names are arbitrary: number them.
  let numbered := (List.range info.levelParams.length).map fun i => Level.param (.mkSimple s!"u{i}")
  let writeOut (e : Expr) : Json :=
    let (_, w) := (write env own (e.instantiateLevelParams info.levelParams numbered)).run {}
    Json.mkObj [("text", w.text), ("used", Lean.toJson (w.used.toList.map (toString ∘ privateToUserName)))]
  let value := match info with
    | .defnInfo v => some v.value
    | .opaqueInfo v => some v.value
    | _ => none
  let shape := match info with
    | .inductInfo v => s!"{v.numParams} {v.numIndices} {v.isUnsafe}"
    | .ctorInfo v => s!"{v.induct} {v.cidx} {v.numParams} {v.numFields}"
    | .defnInfo v => if v.safety == .safe then "" else "unsafe or partial"
    | .opaqueInfo v => if v.isUnsafe then "unsafe" else ""
    | _ => ""
  let parts := match info with
    | .inductInfo v => v.ctors
    | _ => []
  let axioms := match info with
    | .thmInfo _ | .defnInfo _ | .opaqueInfo _ | .axiomInfo _ =>
      ((collectAxioms info.name : StateM Environment _).run env).1
    | _ => #[]
  -- Use the original elaborated theorem, never the pretty-printed goal, to
  -- determine which type a proposed refutation has to prove.
  let negation := match info with
    | .thmInfo v => if negate && v.levelParams.isEmpty then writeOut (mkNot v.type) else Json.null
    | _ => Json.null
  -- A gap in a helper, a type, or part of a value must not open the whole
  -- definition. getSorry? keeps Lean's label but strips further applications.
  let openValue := match value with
    | some body =>
      let v := body.consumeMData
      !info.type.hasSorry && v.isNonSyntheticSorry && v.getSorry? == some v
    | none => false
  Json.mkObj [
    ("negation", negation),
    ("name", toString (privateToUserName info.name)), ("private", isPrivateName info.name),
    ("kind", kindOf info), ("levels", info.levelParams.length),
    ("shape", shape), ("parts", Lean.toJson (parts.map (toString ∘ privateToUserName))), ("line", Lean.toJson (lineOf env info.name)),
    ("type", writeOut info.type), ("value", (value.map writeOut).getD .null),
    ("hole", leavesGap env info.name), ("open_value", openValue),
    ("axioms", Lean.toJson (axioms.map toString))]

/-- Everything a compiled module declares, with the axioms each part rests on. -/
def inspect (request : Json) : IO Json := do
  let .ok module := request.getObjValAs? String "module" | throw <| .userError "missing module"
  let negate := (request.getObjValAs? Bool "negate").toOption.getD false
  let env ← importModules #[{ module := module.toName }] {}
  let some own := env.getModuleIdx? module.toName | throw <| .userError "module did not load"
  let some data := env.header.moduleData[own.toNat]? | throw <| .userError "module has no data"
  return Json.mkObj [
    ("imports", Lean.toJson (data.imports.map (toString ·.module))),
    ("axioms", Lean.toJson ((reachableAxioms env data.constNames).map toString)),
    ("constants", .arr (data.constNames.filterMap fun name =>
      if isHelper name && (lineOf env name).isNone then none
      else (env.find? name).map (constantJson env own negate)))]

/-! ### The state of a project -/

/-- What an extension stored about the declarations of a compiled file. -/
unsafe def stored (ext : MapDeclarationExtension α) (data : ModuleData) : Array (Name × α) :=
  match data.entries.find? (·.1 == ext.name) with
  | some (_, entries) => unsafeCast entries
  | none => #[]

/-- What the compiled files of a project declare, where, which of these declarations
each one uses, and whether it leaves a gap itself. What Lean split off from a
declaration counts as part of it. Nothing is imported, so this takes no time.
`files` has the parts of each module: `A.olean`, and what the module system adds. -/
unsafe def status (request : Json) : IO Json := do
  let files ← IO.ofExcept <| request.getObjValAs? (Array (String × Array String)) "files"
  let mut modules := #[]
  let mut project : NameSet := {}
  for (module, parts) in files do
    let read := (← readModuleDataParts (parts.map (⟨·⟩))).map (·.1)
    let some data := read.back? | continue
    let mut lines : NameMap Nat := {}
    for part in read do
      for (name, ranges) in stored declRangeExt part do
        unless isHelper name do
          lines := lines.insert name ranges.selectionRange.pos.line
          project := project.insert name
    modules := modules.push (module, data, lines)
  let mut out := #[]
  for (module, data, lines) in modules do
    let here : Std.HashMap Name ConstantInfo := .ofList (data.constNames.zip data.constants).toList
    let mut declared := #[]
    for name in data.constNames do
      let some line := lines.find? name | continue
      let mut uses := #[]
      let mut gap := false
      let mut compiled := false
      let mut seen : NameSet := {}
      let mut todo := #[name]
      while true do
        let some c := todo.back? | break
        todo := todo.pop
        if seen.contains c then continue
        seen := seen.insert c
        if c == ``Lean.ofReduceBool || c == ``Lean.trustCompiler then compiled := true
        if c != name && project.contains c then uses := uses.push (toString (privateToUserName c))
        else if let some info := here[c]? then
          if c != name && info matches .axiomInfo _ then compiled := true       -- made by `native_decide`
          let values := match info with
            | .thmInfo v => #[v.value] | .defnInfo v => #[v.value] | .opaqueInfo v => #[v.value] | _ => #[]
          for e in values.push info.type do
            gap := gap || e.hasSorry
            todo := todo ++ e.getUsedConstants
          if let .ctorInfo v := info then todo := todo.push v.induct
      let some info := here[name]? | continue
      declared := declared.push <| Json.mkObj [
        ("name", toString (privateToUserName name)), ("kind", kindOf info), ("line", line),
        ("gap", gap), ("compiled", compiled), ("uses", Lean.toJson uses)]
    out := out.push <| Json.mkObj [("module", module),
      ("imports", Lean.toJson (data.imports.map (toString ·.module))), ("declared", .arr declared)]
  return Json.mkObj [("modules", .arr out)]

/-! ### Shortening proofs

One command is elaborated again and again with small edits, starting from the
state just before it, so imports are loaded only once. -/

/-- Replace the bytes `start..stop` of the source by `text`. -/
structure Edit where
  start : Nat
  stop : Nat
  text : String
  note : String

def bytes (src : String) (start stop : Nat) : String :=
  String.fromUTF8! (src.toUTF8.extract start stop)

def Edit.apply (e : Edit) (src : String) : String :=
  bytes src 0 e.start ++ e.text ++ bytes src e.stop src.utf8ByteSize

/-- Heartbeats spent by `x`. -/
def spent (x : IO α) : IO (α × Nat) := do
  let start ← IO.getNumHeartbeats
  let a ← x
  return (a, (← IO.getNumHeartbeats) - start)

def hasSorryWarning (log : MessageLog) : IO Bool :=
  log.toArray.anyM fun m => return ((← m.data.toString).splitOn "`sorry`").length > 1

def rangeOf (stx : Syntax) : Nat × Nat :=
  match stx.getRange? with
  | some r => (r.start.byteIdx, r.stop.byteIdx)
  | none => (0, 0)

/-- The tactic steps of every tactic block, outermost blocks first. -/
partial def tacticBlocks (stx : Syntax) (acc : Array (Array Syntax) := #[]) : Array (Array Syntax) :=
  let kind := stx.getKind
  let acc :=
    if kind == ``Parser.Tactic.tacticSeq1Indented then
      acc.push (stx[0].getSepArgs.filter (·.getRange?.isSome))
    else if kind == ``Parser.Tactic.tacticSeqBracketed then
      acc.push (stx[1].getSepArgs.filter (·.getRange?.isSome))
    else acc
  stx.getArgs.foldl (fun acc s => tacticBlocks s acc) acc

/-- Bracketed lists such as the lemmas given to `simp [a, b]`: the entries and
commas between the brackets, and the range of the whole list. -/
partial def lemmaLists (stx : Syntax) (acc : Array (Array Syntax × Nat × Nat) := #[]) :
    Array (Array Syntax × Nat × Nat) :=
  let args := stx.getArgs
  let acc := (List.range (args.size - 2)).foldl (init := acc) fun acc i =>
    if args[i]!.isToken "[" && args[i + 2]!.isToken "]" then
      acc.push (args[i + 1]!.getArgs, (rangeOf args[i]!).1, (rangeOf args[i + 2]!).2)
    else acc
  args.foldl (fun acc s => lemmaLists s acc) acc

/-- The line around byte `i`: where it starts and where the next one starts. -/
def lineAround (src : ByteArray) (i : Nat) : Nat × Nat := Id.run do
  let mut a := i
  while a > 0 && src[a - 1]! != 10 do a := a - 1
  let mut b := i
  while b < src.size && src[b]! != 10 do b := b + 1
  return (a, min (b + 1) src.size)

def oneLine (text : String) : String :=
  let words := (text.split Char.isWhitespace).toList.map toString |>.filter (· != "")
  let text := " ".intercalate words
  if text.length > 60 then (text.take 57).toString ++ "..." else text

/-- Remove step `i` of a block, together with its line when it has one to itself. -/
def dropStep (src : String) (steps : Array Syntax) (i : Nat) : Edit :=
  let data := src.toUTF8
  let (start, stop) := rangeOf steps[i]!
  let note := s!"removed `{oneLine (bytes src start stop)}`"
  let blank (a b : Nat) := (bytes src a b).all Char.isWhitespace
  let (lineStart, _) := lineAround data start
  let (_, lineStop) := lineAround data stop
  let previous := if i == 0 then 0 else (rangeOf steps[i - 1]!).2
  if blank lineStart start && blank stop lineStop then
    { start := lineStart, stop := lineStop, text := "", note }
  else if i + 1 < steps.size && !(blank stop lineStop && previous > lineStart) then
    { start, stop := (rangeOf steps[i + 1]!).1, text := "", note }
  else
    { start := previous, stop, text := "", note }

/-- Every edit worth trying on a command, most rewarding first. -/
def edits (src : String) (stx : Syntax) (hammers : Array String) : Array Edit := Id.run do
  let mut out := #[]
  let blocks := (tacticBlocks stx).filter (!·.isEmpty)
  for steps in blocks do
    let stop := (rangeOf steps.back!).2
    for i in [0:steps.size] do
      let (start, _) := rangeOf steps[i]!
      let count := steps.size - i
      let old := bytes src start stop
      -- Swapping one hammer for another gains nothing.
      if hammers.contains old then continue
      let was := if count == 1 then s!"`{oneLine old}`" else s!"{count} steps"
      for h in hammers do
        if h.utf8ByteSize < stop - start then
          out := out.push { start, stop, text := h, note := s!"replaced {was} by `{h}`" }
  for steps in blocks do
    if steps.size > 1 then
      for i in (List.range steps.size).reverse do out := out.push (dropStep src steps i)
  for (items, listStart, listStop) in lemmaLists stx do
    if items.size == 1 then
      let space := if listStart > 0 && src.toUTF8[listStart - 1]! == 32 then 1 else 0
      out := out.push { start := listStart - space, stop := listStop, text := "", note :=
        s!"dropped `{oneLine (bytes src listStart listStop)}`" }
    -- `items` alternates entries and commas.
    for k in [0:(items.size + 1) / 2] do
      let (start, stop) := rangeOf items[2 * k]!
      if stop > start then
        let (a, b) := if 2 * k + 2 < items.size then (start, (rangeOf items[2 * k + 2]!).1)
          else if k > 0 then ((rangeOf items[2 * k - 2]!).2, stop) else (start, stop)
        out := out.push { start := a, stop := b, text := "", note :=
          s!"dropped `{oneLine (bytes src start stop)}` from a lemma list" }
  return out

/--
Shorten the proofs in a file. Every edit is kept only if its command still
elaborates without errors or `sorry`, declares things of the same type, and does
not become much slower to check. Answers with the new text of each changed command.
-/
unsafe def shorten (cache : Cache) (request : Json) : IO Json := do
  let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
  let fileName := (request.getObjValAs? String "name").toOption.getD path
  let hammers := (request.getObjValAs? (Array String) "tactics").toOption.getD #[]
  let decl := (request.getObjValAs? String "decl").toOption
  let seconds := (request.getObjValAs? Nat "seconds").toOption.getD 120
  let opts ← parseOptions (request.getObjValD "options")
  let src ← IO.FS.readFile path
  let run (src : String) (pos : Nat) (before : Command.State) :=
    return (← runCommand (Parser.mkInputContext src fileName) pos before).settled
  -- What runs in the background is not counted in what a command costs.
  let alone (s : Command.State) (more : Options → Options := id) :=
    { s with scopes := s.scopes.map fun s => { s with opts := more (Elab.async.set s.opts false) } }
  let (first, start) ← start cache src (Parser.mkInputContext src fileName) opts
  if first.messages.hasErrors then return Json.mkObj [("messages", ← messagesJson first.messages)]
  let deadline := (← IO.monoMsNow) + seconds * 1000
  let mut state := first
  let mut pos := start
  let mut changed := #[]
  let mut finished := true
  repeat
    let step ← run src pos state
    let { stx, after, .. } := step
    let some next := step.next? pos | break
    if after.messages.hasErrors then return Json.mkObj [("messages", ← messagesJson after.messages)]
    if next ≤ pos then break
    let (start, stop) := rangeOf stx
    let names := newTheorems state.env after.env
    let wanted := !names.isEmpty && (decl.map fun d => names.any (named · d)).getD true
    if wanted && !(← hasSorryWarning after.messages) then
      let (_, cost) ← spent (run src pos (alone state))
      let limit := max (2 * cost) 20000000
      let mut text := src
      let mut stx := stx
      let mut notes := #[]
      let mut again := true
      -- Restart from the first edit after each success: positions have moved.
      while again do
        again := false
        for e in edits text stx hammers do
          if (← IO.monoMsNow) > deadline then finished := false; break
          let candidate := e.apply text
          let { stx := stx', after := after', .. } ← run candidate pos (alone state (maxHeartbeats.set · (limit / 1000)))
          let expected := stop - (src.utf8ByteSize - candidate.utf8ByteSize)
          if (rangeOf stx').2 == expected && !after'.messages.hasErrors
              && !(← hasSorryWarning after'.messages) && sameTypes names after.env after'.env then
            text := candidate; stx := stx'; notes := notes.push e.note; again := true
            break
      if !notes.isEmpty then
        let stop' := stop - (src.utf8ByteSize - text.utf8ByteSize)
        changed := changed.push <| Json.mkObj [
          ("start", start), ("stop", stop), ("text", bytes text start stop'),
          ("decls", Lean.toJson (names.map toString)), ("notes", Lean.toJson notes)]
    state := after
    pos := next
  return Json.mkObj [("changed", .arr changed), ("finished", finished)]
where
  newTheorems (before after : Environment) : Array Name :=
    after.constants.map₂.foldl (init := #[]) fun names name info =>
      match info with
      | .thmInfo _ => if before.contains name || isHelper name then names else names.push name
      | _ => names
  sameTypes (names : Array Name) (a b : Environment) : Bool :=
    names.all fun n => match a.find? n, b.find? n with
      | some x, some y => x.type == y.type && x.levelParams == y.levelParams
      | _, _ => false

/-! ### Learning from other proofs

Proofs in one file resemble each other: the same lemmas help again, and sometimes a whole
proof does, with a few names changed. The same goes for theorems that say something similar
elsewhere. So what was done there is tried where a goal is like the one it was done to. -/

/-- A tactic in some proof, or all of a proof, and the goal it was used on. -/
structure Example where
  /-- The text in pieces. Between them stand the `variables`. -/
  pieces : Array String
  /-- The variables it names, each with the nature of its type. -/
  variables : Array (Name × Name)
  about : Option Name
  /-- The constants in the statement of the goal. -/
  there : Array Name
  /-- The theorem that is proved there. -/
  origin : Name
  whole : Bool := false

structure Experience where
  examples : Array Example := #[]
  /-- The weight of a constant: the fewer goals have it, the more it tells. -/
  weight : Std.HashMap Name Float := {}

/-- What an expression is about: `f` for `f x y`, nothing for a variable. -/
def headOf (e : Expr) : Option Name :=
  match e.consumeMData.getAppFn with
  | .const name _ => some (if name == ``GE.ge then ``LE.le else if name == ``GT.gt then ``LT.lt else name)
  | _ => none

/-- What a type is about, also when that is no constant. -/
def nature (type : Expr) : Name :=
  match headOf type with
  | some name => name
  | none => match type.consumeMData.getAppFn with
    | .sort _ => `«a type» | .fvar _ | .bvar _ => `«a variable» | .forallE .. => `«a function» | _ => .anonymous

/-- The names that somebody wrote in some syntax: where each starts, and how long it is. -/
partial def namesIn (stx : Syntax) (found : Array (Nat × Nat × Name) := #[]) : Array (Nat × Nat × Name) :=
  match stx with
  | .ident (.original _ pos _ _) raw name _ => found.push (pos.byteIdx, raw.bsize, name)
  | .node _ _ args => args.foldl (fun found s => namesIn s found) found
  | _ => found

/-- What a name in an example stands for, if it is not to stay as it is. -/
inductive Meant where
  /-- It starts with a variable, whose type has this nature. -/
  | variable (nature : Name)
  /-- A constant that is called something else here. -/
  | constant (text : String)

/-- What somebody did to `goal`, as an example. `opening` goes before the text. -/
def Example.of (src : ByteArray) (stx : Syntax) (range : Nat × Nat) (goal : Expr) (meant : Name → Option Meant)
    (origin : Name) (whole := false) (opening := "") : Example := Id.run do
  let text (a b : Nat) := (String.fromUTF8? (src.extract a b)).getD ""
  -- On one line, or moved to the left as a whole.
  let margin := "\n" ++ "".pushn ' ' (range.1 - (lineAround src range.1).1)
  let laid (s : String) : String :=
    if whole then s.replace margin "\n"
    else " ".intercalate ((s.splitOn "\n").zipIdx.map fun (l, i) => if i == 0 then l else l.trimAsciiStart.toString)
  let mut pieces := #[]
  let mut piece := opening
  let mut variables := #[]
  let mut at' := range.1
  for (pos, size, name) in (namesIn stx).qsort (·.1 < ·.1) do
    if pos < at' then continue
    match meant name with
    | some (.variable nature) =>
      pieces := pieces.push (piece ++ laid (text at' pos))
      piece := ""
      variables := variables.push (name.getRoot, nature)
      at' := pos + name.getRoot.toString.utf8ByteSize
    | some (.constant text') =>
      piece := piece ++ laid (text at' pos) ++ text'
      at' := pos + size
    | none => pure ()
  return { pieces := pieces.push (piece ++ laid (text at' range.2)), variables, about := headOf goal,
           there := goal.getUsedConstantsAsSet.toArray, origin, whole }

/-- The tactics of a command as they were written, with what Lean knows about each. -/
def tacticInfos (command : Step) : Std.HashMap (Nat × Nat) (ContextInfo × TacticInfo) := Id.run do
  let written := (tacticBlocks command.stx).flatten.filterMap sourceRange?
  let mut found := {}
  for tree in command.after.infoState.trees do
    -- A tactic that is a macro has its expansion inside it: the outer one comes first.
    found := tree.foldInfo (init := found) fun ctx info found =>
      match info with
      | .ofTacticInfo i => match sourceRange? i.stx with
        | some r => if written.contains r then found.insertIfNew r (ctx, i) else found
        | none => found
      | _ => found
  return found

/-- Is this a tactic to try by itself elsewhere? -/
def single (stx : Syntax) : Bool :=
  (sourceRange? stx).any (fun r => r.2 - r.1 ≤ 400) && (tacticBlocks stx).isEmpty && !isSorryTactic stx

/-- The proof of a theorem from another file, and its single steps, from its `text` there and
the namespaces that were open. Only the goal at the beginning is known, so all of them
count as done to that. -/
def Example.fromElsewhere (goal : Goal) (name : Name) (opened : Array String) (text : String) : Array Example := Id.run do
  let env := goal.ctx.env
  let some info := env.find? name | return #[]
  let opened := opened.toList.map fun space => OpenDecl.simple space.toName []
  let options := goal.ctx.options
  let (stx, _, messages) := Parser.parseCommand (Parser.mkInputContext text "elsewhere")
    { env, options, currNamespace := name.getPrefix, openDecls := opened ++ goal.ctx.openDecls } {} {}
  if messages.hasErrors then return #[]
  let some body := (stx.find? (·.isOfKind ``Parser.Command.declValSimple)).map (·[1]) | return #[]
  let some range := sourceRange? body | return #[]
  let mut type := info.type.consumeMData
  let mut variables : Array (Name × Name) := #[]
  while type.isForall do
    variables := variables.push (type.bindingName!.eraseMacroScopes, nature type.bindingDomain!)
    type := type.bindingBody!.consumeMData
  let meant (n : Name) : Option Meant := do
    if let some (_, nature) := variables.find? (·.1 == n.getRoot) then return .variable nature
    unless (ResolveName.resolveGlobalName env options goal.ctx.currNamespace goal.ctx.openDecls n).isEmpty do none
    let (full, fields) ← (ResolveName.resolveGlobalName env options name.getPrefix opened n).head?
    return .constant (".".intercalate (toString full :: fields))
  let example' (stx : Syntax) (range : Nat × Nat) (whole : Bool) (opening := "") : Example :=
    .of text.toUTF8 stx range type meant name whole opening
  if !body[0].isToken "by" then return #[example' body range true "exact "]
  let some block := (tacticBlocks body)[0]? | return #[]
  let some first := block[0]? >>= sourceRange? | return #[]
  let some last := block.back? >>= sourceRange? | return #[]
  return #[example' body (first.1, last.2) true] ++ (block.filter single).filterMap fun stx => (sourceRange? stx).map (example' stx · false)

/-- Everything that was done in a file, except by the command around byte `gap`, together
with examples from elsewhere. -/
def learn (src : ByteArray) (steps : Array Step) (gap : Nat) (elsewhere : Array Example) : Experience := Id.run do
  let mut examples := elsewhere
  for command in steps do
    let some r := command.stx.getRange? | continue
    if r.start.byteIdx ≤ gap && gap < r.stop.byteIdx then continue
    let infos := tacticInfos command
    let blocks := tacticBlocks command.stx
    let body? := (command.stx.find? (·.isOfKind ``Parser.Command.declValSimple)).map (·[1])
    let variables (mctx : MetavarContext) (lctx : LocalContext) (name : Name) : Option Meant := do
      let d ← lctx.findFromUserName? name.getRoot
      if d.isImplementationDetail then none else some (.variable (nature (instantiateMVarsCore mctx d.type).1))
    -- An example from what was done to the goal at one of the tactics.
    let done (stx : Syntax) (range first : Nat × Nat) (whole : Bool) : Option Example := do
      let (ctx, i) ← infos[first]?
      let d ← i.mctxBefore.findDecl? (← i.goalsBefore.head?)
      return .of src stx range (instantiateMVarsCore i.mctxBefore d.type).1 (variables i.mctxBefore d.lctx)
        (ctx.parentDecl?.getD .anonymous) whole
    for block in blocks do
      for stx in block do
        let some r := sourceRange? stx | continue
        if single stx then examples := examples ++ (done stx r r false).toArray
    let some body := body? | continue
    let some range := sourceRange? body | continue
    if range.2 - range.1 > 3000 || (body.find? fun s => isSorryTactic s || isSorryTerm s).isSome then continue
    if body[0].isToken "by" then
      let some block := blocks[0]? | continue
      let some first := block[0]? >>= sourceRange? | continue
      let some last := block.back? >>= sourceRange? | continue
      examples := examples ++ (done body (first.1, last.2) first true).toArray
    else
      let here := command.after.infoState.trees.foldl (init := none) fun here tree =>
        tree.foldInfo (init := here) fun ctx info here =>
          match here, info with
          | none, .ofTermInfo i => if sourceRange? i.stx == some range then i.expectedType?.map (ctx, i.lctx, ·) else none
          | _, _ => here
      let some (ctx, lctx, type) := here | continue
      examples := examples.push <| .of src body range (instantiateMVarsCore ctx.mctx type).1 (variables ctx.mctx lctx)
        (ctx.parentDecl?.getD .anonymous) true "exact "
  let mut counts : Std.HashMap Name Nat := {}
  for e in examples do
    for name in e.there do counts := counts.alter name fun n => some (n.getD 0 + 1)
  return { examples, weight := counts.map fun _ n => Float.log ((examples.size + 1).toFloat / n.toFloat) }

/-- The text of an example with the variables of another place that are of the same nature.
When there is none, the name counts, or with `leave` a term is left open there. -/
def Example.moved (e : Example) (here : Array (Name × Name)) (leave := false) : Option String := do
  let mut chosen : Array (Name × Option Name) := #[]
  let mut out := e.pieces[0]!
  for h : i in [0:e.variables.size] do
    let (old, nature) := e.variables[i]
    let new := match chosen.find? (·.1 == old) with
      | some (_, new) => new
      | none => ((here.find? (· == (old, nature))).or (here.find? fun (n, k) => k == nature && !chosen.any (·.2 == some n))
          |>.or (here.find? (·.2 == nature)) |>.or (if leave then none else here.find? (·.1 == old))).map (·.1)
    chosen := chosen.push (old, new)
    out := out ++ (match new with | some n => n.toString | none => "?_") ++ e.pieces[i + 1]!
  if chosen.all (·.2.isSome) then return out
  let last := (out.splitOn "\n").getLast!.trimAsciiStart.toString
  if !leave || !["exact ", "refine ", "apply "].any (fun (w : String) => last.startsWith w) then none
  return out.replace "exact " "refine "

/-- The words of a name: `leftZigzag_eq` gives left, Zigzag, _, eq. -/
def wordsOf (name : String) : List String := Id.run do
  let mut words := []
  let mut word := ""
  for c in name.toList do
    let goesOn := !word.isEmpty && word.back != '_' && c != '_' && !c.isUpper && word.back.isDigit == c.isDigit
    if goesOn then word := word.push c
    else
      unless word.isEmpty do words := word :: words
      word := c.toString
  return (if word.isEmpty then words else word :: words).reverse

/-- The words to change in order to get from one name to another: those that stand at the
same place between words that both have. -/
partial def changes (old new : List String) : List (String × String) :=
  match old, new with
  | a :: old', b :: new' =>
    if a == b then changes old' new'
    else
      -- The next word they share, with as many before it on both sides.
      let n := (List.range (min old.length new.length)).find? fun n => n > 0 && old[n]? == new[n]?
      match n with
      | some n => (old.take n).zip (new.take n) ++ changes (old.drop n) (new.drop n)
      | none => if old.length == new.length then old.zip new else []
  | _, _ => []

/-- Change words in the names that a text mentions. -/
def withChanges (text : String) (changes : List (String × String)) : String := Id.run do
  let change (word : String) : String :=
    let lower := word.decapitalize
    match changes.find? fun (a, _) => a.decapitalize == lower with
    | some (_, b) => if word == lower then b.decapitalize else b.capitalize
    | none => word
  let mut out := ""
  let mut name := ""
  for c in text.toList ++ ['\n'] do
    if c.isAlphanum || c == '_' then name := name.push c
    else
      out := out ++ String.join ((wordsOf name).map change) ++ c.toString
      name := ""
  return (out.dropEnd 1).toString

/-- How much two theorems are called alike, from 0 to 1. -/
def alike (a b : Name) : Float :=
  let last (n : Name) := match n with | .str _ s => wordsOf s | _ => []
  let (a, b) := (last a, last b)
  let both := (a.filter b.contains).length
  2 * both.toFloat / (max 1 (a.length + b.length)).toFloat

/-- What was done to goals like this one, the most similar first, as far as it is new. -/
def Experience.recall (x : Experience) (about : Option Name) (there : NameSet) (here : Array (Name × Name))
    (origin : Name) (whole : Bool) (count : Nat) : Array String := Id.run do
  if x.examples.isEmpty then return #[]
  let weigh (n : Name) := x.weight.getD n 0
  let all := there.toArray.foldl (init := 0) (· + weigh ·)
  let mut ranked := #[]
  for h : i in [0:x.examples.size] do
    let e := x.examples[i]
    if e.whole != whole then continue
    let (both, own) := e.there.foldl (init := (0.0, 0.0)) fun (both, own) n =>
      let w := weigh n
      (if there.contains n then both + w else both, own + w)
    let same := both / (max 0.01 (all + own - both)) + (if e.about == about then 0.3 else 0) + (if whole then alike e.origin origin else 0)
    -- What is near in the file is more alike.
    ranked := ranked.push (same + i.toFloat / x.examples.size.toFloat / 20, e)
  let mut out := #[]
  let mut used := 0
  for (_, e) in ranked.qsort (·.1 > ·.1) do
    if used ≥ count then break
    let moved := [e.moved here, e.moved here (leave := true)].filterMap id
    if moved.isEmpty then continue
    let last (n : Name) := match n with | .str _ s => wordsOf s | _ => []
    let change := if alike e.origin origin < 0.4 then [] else changes (last e.origin) (last origin)
    -- `left` becomes `right`, and perhaps the other way round as well.
    let texts := moved.flatMap fun text => [withChanges text change, withChanges text (change ++ change.map fun (a, b) => (b, a)), text]
    let new := texts.eraseDups.filter (!out.contains ·)
    unless new.isEmpty do used := used + 1
    out := out ++ new.toArray
  return out

/-! ### Searching for a proof, one small step after another

A lemma that fits a goal leaves smaller goals, and a rewrite turns a goal into another
one. This looks through such steps, the most promising first, until nothing is left. A
step is not even tried before its turn comes: most of them never matter. -/

/-- A line of a proof: a tactic for the first goal, and how many goals it puts in its place. -/
structure Move where
  tactic : String
  left : Nat

/-- A goal to be proved before those after it. -/
structure Duty where
  /-- How many goals come after it. -/
  after : Nat
  /-- Set once it is proved: no other proof of it is needed. -/
  done : IO.Ref Bool

/-- What some moves lead to. -/
structure Reached where
  cost : Nat
  goals : List MVarId
  state : Meta.SavedState
  /-- The last one first. -/
  moves : List Move := []
  duties : List Duty := []

/-- What to do next, by what it costs: a tactic to try somewhere, or nothing but to look
at the goals there. The newest comes first among equals. -/
abbrev Waiting := Std.TreeMap Nat (List (Reached × String))

def Waiting.add (w : Waiting) (cost : Nat) (r : Reached) (tactic : String) : Waiting :=
  w.alter cost fun others => some ((r, tactic) :: others.getD [])

def Waiting.next (w : Waiting) : Option (Nat × Reached × String) × Waiting :=
  match w.minEntry? with
  | some (cost, [next]) => (some (cost, next), w.erase cost)
  | some (cost, next :: others) => (some (cost, next), w.insert cost others)
  | _ => (none, w)

/-- The moves as lines of a proof. When one leaves several goals, each gets a bullet. -/
partial def outline (moves : List Move) : List String × List Move :=
  match moves with
  | [] => ([], [])
  | m :: rest =>
    if m.left == 1 then
      let (lines, rest) := outline rest
      (m.tactic.splitOn "\n" ++ lines, rest)
    else (List.range m.left).foldl (init := (m.tactic.splitOn "\n", rest)) fun (lines, rest) _ =>
      let (own, rest) := outline rest
      (lines ++ (own.zipIdx.map fun (line, i) => (if i == 0 then "· " else "  ") ++ line), rest)

/-- What the threads of a search share. -/
structure Search where
  goal : Goal
  limits : Limits
  waiting : IO.Ref Waiting
  seen : IO.Ref (Std.HashSet UInt64)
  /-- How many threads may still add something, and how often one took something up. -/
  working : IO.Ref Nat
  taken : IO.Ref Nat
  /-- The work done so far, in heartbeats. Unlike time, it does not depend on what else the
  machine has to do. -/
  spent : IO.Ref Nat
  found : IO.Ref (Option Attempt)
  /-- An error that is not the failure of a step. -/
  problem : IO.Ref String
  deadline : Nat
  stop : IO.CancelToken
  /-- Lists the lemmas of the library for `exact?`, once for all threads. -/
  library : Task (Except IO.Error Unit)
  /-- What was done elsewhere in the file. -/
  experience : Experience
  /-- By the first word of a tactic: how often it was tried, how often it finished a goal, and
  the work it took, in millions of heartbeats. -/
  record : IO.Ref (Std.HashMap String (Nat × Nat × Nat))

/-- A lemma or a hypothesis to work with, and what can be done with it. -/
structure Premise where
  text : String
  /-- The lower, the more promising. -/
  cost : Nat
  head : Option Name
  /-- Both sides of an equation or an equivalence. -/
  sides : Option (Option Name × Option Name) := none
  isIff : Bool := false
  /-- The assumptions that have to be named, with what they are about. -/
  needs : Array (Name × Name) := #[]
  /-- The conclusion does not tell what all of this is about. -/
  hidden : Bool := false
  /-- The statements that it takes for granted, with what they are about. -/
  facts : Array (Name × Name) := #[]
  /-- Can `grind` use it? It has to find patterns in it. -/
  grinds : Bool := false

def Premise.of (env : Environment) (text : String) (cost : Nat) (type : Expr) : Premise := Id.run do
  let mut type := type.consumeMData
  let mut needs := #[]
  let mut data := #[]
  let mut facts := #[]
  while type.isForall do
    let named := type.bindingInfo!.isExplicit && !type.bindingName!.hasMacroScopes
    if let some head := headOf type.bindingDomain! then
      if named then needs := needs.push (type.bindingName!, head)
    let body := headOf type.bindingDomain!.getForallBody
    let says := (body >>= env.find?).any (·.type.getForallBody.isProp)
    if named && says then facts := facts.push (type.bindingName!, body.getD .anonymous)
    data := data.push (!says && !type.bindingInfo!.isInstImplicit)
    type := type.bindingBody!.consumeMData
  let hidden := (Array.range data.size).any fun i => data[i]! && !type.hasLooseBVar (data.size - 1 - i)
  let sides := if type.isAppOfArity ``Eq 3 then some (headOf (type.getArg! 1), headOf (type.getArg! 2))
    else if type.isAppOfArity ``Iff 2 then some (headOf (type.getArg! 0), headOf (type.getArg! 1)) else none
  return { text, cost, head := headOf type, sides, isIff := type.isAppOf ``Iff, needs, hidden, facts }

/-- The lemma with everything filled in that it takes for granted, if all of that is `given`. -/
def Premise.applied (p : Premise) (given : Array (Name × Name)) : Option String := do
  let mut chosen := #[]
  for (name, need) in p.facts do
    let new ← (given.find? fun (h, k) => k == need && h == name && !chosen.contains h)
      <|> (given.find? fun (h, k) => k == need && !chosen.contains h) <|> given.find? (·.2 == need)
    chosen := chosen.push new.1
  if chosen.isEmpty then none
  return " ".intercalate (p.text :: ((p.facts.zip chosen).map fun ((name, _), h) => s!"({name} := {h})").toList)

/-- Ways to say what the conclusion leaves open: with something that is given, as pairs of a
name and what that is about. -/
def Premise.filled (p : Premise) (here : Array (Name × Name)) : Array String :=
  if !p.hidden then #[] else
    p.needs.flatMap fun (name, need) =>
      ((here.filter (·.2 == need)).extract 0 3).map fun (x, _) => s!"{p.text} ({name} := {x})"

/-- How to write a constant so that it means this one here. -/
def written (name : Name) : MetaM String := do
  let short := privateToUserName name
  let text ← unresolveNameGlobal name
  return if (← resolveGlobalName text).any (·.1 == name) then text.toString else s!"_root_.{short}"

/-- The lemmas in the order they were given: the first ones cost least. -/
def premisesOf (names : Array String) : MetaM (Array Premise) := do
  let env ← getEnv
  let mut out := #[]
  for h : i in [0:names.size] do
    let short := names[i].toName
    let some name := [short, mkPrivateName env short].find? env.contains | continue
    let some info := env.find? name | continue
    out := out.push (.of env (← written name) (3 * Nat.log2 (i + 1)) info.type)
  return out

/-- A number for some goals. The names of variables do not matter, but it does matter how
many there are: `intro` is a step, although it only moves something. -/
def fingerprint (goals : List MVarId) : MetaM UInt64 :=
  goals.foldlM (init := 7) fun key g => g.withContext do
    let type ← instantiateMVars (← g.getType)
    let xs := (← getLCtx).foldl (init := #[]) fun xs d => if d.isImplementationDetail then xs else xs.push d.toExpr
    let key := mixHash key (hash xs.size)
    if type.hasExprMVar then return mixHash key type.hash
    let all ← mkForallFVars xs type
    return mixHash key (← instantiateMVars all).hash

/-- Run a tactic on the first goal. None when it fails. -/
def step? (stop : IO.CancelToken) (g : MVarId) (tactic : String) (heartbeats : Nat) :
    MetaM (Option (List MVarId)) := do
  let .ok stx := parseTactics (← getEnv) tactic | return none
  withTheReader Core.Context (fun c => { c with fileMap := .ofString (wrap tactic) }) <| tryCatchRuntimeEx
    (do
      let (rest, _) ← bounded heartbeats (some stop) (Lean.Elab.runTactic g stx)
      return if (← Core.getMessageLog).hasErrors then none else some rest)
    (fun _ => return none)

/-- What `exact?` and its relatives suggest, on one line. -/
def suggested (text : String) : String :=
  let text := ((text.splitOn "Try this:").getD 1 "").trimAscii.toString
  let text := if text.startsWith "[" then ((text.splitOn "] ").drop 1 |> "] ".intercalate) else text
  " ".intercalate <| ((text.splitOn "\n").map (·.trimAscii.toString)).filter (· ≠ "")

/-- New names, one for each binder of the type. -/
def freshNames (type : Expr) (taken : LocalContext) : Array Name := Id.run do
  let mut type := type
  let mut names := #[]
  while type.isForall do
    let own := type.bindingName!.eraseMacroScopes
    let base := if own.isAnonymous || own == `a || own.isInternal then (if type.isArrow then `h else `x) else own
    let mut name := base
    let mut i := 1
    while taken.usesUserName name || names.contains name do
      name := base.appendIndexAfter i
      i := i + 1
    names := names.push name
    type := type.bindingBody!
  return names

/-- A goal, with what its hypotheses and its statement are about. -/
structure Seen where
  target : Expr
  about : Option Name
  /-- The constants in the statement. -/
  there : NameSet
  /-- The hypotheses that have a name, with what they say. -/
  given : Array (LocalDecl × Expr) := #[]
  /-- Nothing in the statement is left open. -/
  known : Bool

def see (g : MVarId) : MetaM Seen := g.withContext do
  let target := (← instantiateMVars (← g.getType)).consumeMData
  let mut given := #[]
  for d in ← getLCtx do
    if d.isImplementationDetail || d.userName.hasMacroScopes || d.userName.isInternal then continue
    let type := (← instantiateMVars d.type).consumeMData
    if ← isProp type then given := given.push (d, type)
  return { target, about := headOf target, there := target.getUsedConstantsAsSet, given, known := !target.hasExprMVar }

/-- A step that is right whatever comes after it. With `others`, there is also a statement to
prove, which may fill in what is only data here. -/
def obvious? (s : Seen) (others : Bool) : MetaM (Option String) := do
  let lctx ← getLCtx
  let new (base : Name) := (lctx.getUnusedName base).toString
  if !(← isProp s.target) then return if others then some "rotate_left" else none
  if s.target.isForall then return some s!"intro {" ".intercalate ((freshNames s.target lctx).map toString).toList}"
  if s.target.isAppOf ``And then return some "constructor"
  for (d, type) in s.given do
    let h := d.userName
    if type.isAppOf ``And then return some s!"obtain ⟨{h}, {new `h}⟩ := {h}"
    if type.isAppOf ``Exists then
      return some s!"obtain ⟨{new ((freshNames (type.getArg! 1).bindingBody! lctx).getD 0 `x)}, {h}⟩ := {h}"
    if type.isConstOf ``False then return some s!"exact {h}.elim"
  return none

/-- Tactics that are quick to tell whether they finish a goal like this. -/
def quick (s : Seen) : MetaM (Array String) := do
  if !s.known then return #["assumption", "rfl"]
  if (← isClass? s.target).isSome then return #["assumption", "infer_instance"]
  let some about := s.about | return #["assumption", "simp"]
  let mut out := #["assumption", "rfl"]
  let any (names : List Name) := names.any s.there.contains
  let order := about == ``LE.le || about == ``LT.lt
  let relation := order || about == ``Eq || about == ``Ne
  if (relation || [``False, ``Not, ``Iff, ``Or, ``Dvd.dvd].contains about) && (any [``Nat, ``Int] || about == ``False) then
    out := out.push "omega"
  if about == ``Eq && any [``HAdd.hAdd, ``HMul.hMul, ``HSub.hSub, ``HPow.hPow, ``Neg.neg] then out := out.push "ring1"
  if (order && ((s.target.getArg! 2).isAppOf ``OfNat.ofNat || (s.target.getArg! 2).isAppOf ``Zero.zero)) || about == ``Ne then
    out := out.push "positivity"
  unless relation || [``False, ``Not, ``Iff, ``Or, ``Exists].contains about do out := out.push "fun_prop"
  return out

/-- `grind` with several lemmas at once: with a few, and with many. -/
def grinding (lemmas : Array Premise) (extra : Nat := 0) : Array (Nat × String) :=
  let all := (lemmas.filter (·.grinds)).toList.map (·.text)
  #[(6, 0, 6), (10, 6, 20)].filterMap fun (cost, more, n) =>
    if all.length ≤ more then none else some (cost + extra, s!"grind [{", ".intercalate (all.take n)}]")


/-- Tactics that finish a goal or are of no use, and take their time. -/
def strong (s : Seen) (lemmas : Array Premise) : Array (Nat × String) := Id.run do
  if !s.known then return #[(12, "exact?")]
  let mut out := #[(7, "grind"), (7, "exact?"), (10, "aesop")]
  out := out ++ grinding lemmas 3
  if [``LE.le, ``LT.lt, ``Eq, ``False].any (s.about == some ·) then
    out := out ++ #[(8, "linarith"), (15, "nlinarith")]
  return out

/-- Stands for a look at the lemmas of the library that fit a goal. -/
def lookThrough : String := "library"

/-- Lemmas of the library whose conclusion fits the goal, those that leave the least first. -/
def fitting (stop : IO.CancelToken) (g : MVarId) : MetaM (Array (Nat × String)) := g.withContext do
  let before ← Meta.saveState
  let env ← getEnv
  let here := (← getLCtx).foldl (init := #[]) fun here d =>
    if d.isImplementationDetail || d.userName.hasMacroScopes then here
    else match headOf d.type with | some head => here.push (d.userName, head) | none => here
  let mut out := #[]
  let mut open' := 0
  for (name, side) in (← LibrarySearch.libSearchFindDecls (← instantiateMVars (← g.getType))).extract 0 150 do
    if out.size == 30 || (← stop.isSet) then break
    let left? : Option Nat ← tryCatchRuntimeEx (bounded 2000 (some stop) do
        let new ← withReducible <| g.apply (← LibrarySearch.mkLibrarySearchLemma name side)
        let left ← new.filterM fun n => return !(← n.isAssigned) && !(← withReducible n.assumptionCore)
        return some left.length)
      (fun _ => return none)
    before.restore
    if let some left := left? then
      let turn := match side with | .mp => ".mp" | .mpr => ".mpr" | _ => ""
      out := out.push (1 + 5 * left + Nat.log2 (out.size + 1), s!"apply {← written name}{turn}")
    else if open' < 12 && side matches .none then
      if let some info := env.find? name then
        for text in (Premise.of env (← written name) 0 info.type).filled here do
          out := out.push (6 + Nat.log2 (open' + 1), s!"apply {text}")
          open' := open' + 1
  return out

/-- Steps that may make sense for a goal, with what each costs. -/
def movesFor (s : Seen) (lemmas : Array Premise) : MetaM (Array (Nat × String)) := do
  let { target, about, there, given, .. } := s
  let env ← getEnv
  let lctx ← getLCtx
  let any (names : List Name) := names.any there.contains
  let sides? := if target.isAppOfArity ``Eq 3 then some (target.getArg! 1, target.getArg! 2)
    else if target.isAppOfArity ``Iff 2 then some (target.getArg! 0, target.getArg! 1)
    else if target.getAppNumArgs == 4 && (about == some ``LE.le || about == some ``LT.lt || about == some ``HasSubset.Subset) then
      some (target.getArg! 2, target.getArg! 3) else none
  let mut out := #[(3, "simp"), (8, "simp_all")]
  if !given.isEmpty then out := out.push (7, "simp [*]")
  if !s.known then
    -- What is open in it is filled in by what fits, not by rewriting.
    for (d, type) in given do
      if (headOf (← instantiateForallBody type)) == about then out := out.push (5, s!"apply {d.userName}")
    for p in lemmas do
      if p.head.isSome && p.head == about then out := out.push (8 + p.cost, s!"apply {p.text}")
      if p.isIff then
        if let some (left, right) := p.sides then
          if right.isSome && right == about then out := out.push (10 + p.cost, s!"apply {p.text}.mp")
          if left.isSome && left == about then out := out.push (11 + p.cost, s!"apply {p.text}.mpr")
    return out ++ (← reversed about)
  -- What the hypotheses are good for.
  for (d, type) in given do
    let h := d.userName.toString
    if type.isAppOf ``Or then out := out.push (10, s!"rcases {h} with {h} | {h}")
    let p := Premise.of env h 0 type
    out := out ++ (← uses { p with cost := 0 } about there target)
    if type.isAppOfArity ``Eq 3 && p.needs.isEmpty then
      let (left, right) := (type.getArg! 1, type.getArg! 2)
      let apart (x e : Expr) := x.isFVar && !e.containsFVar x.fvarId! && !(lctx.get! x.fvarId!).isLet
      if apart left right || apart right left then out := out.push (4, s!"subst {h}")
      if left.isFVar && target.containsFVar left.fvarId! then out := out.push (8, s!"rw [{h}]")
      if right.isFVar && target.containsFVar right.fvarId! then out := out.push (10, s!"rw [← {h}]")
    if p.head.isSome && p.head == about then out := out.push (6, s!"simpa using {h}")
    -- One side is there already: what is left is a step from the other.
    if let some (a, b) := sides? then
      if type.getAppNumArgs == 4 && (p.head == some ``LE.le || p.head == some ``LT.lt) && p.head == about then
        if type.getArg! 2 == a then out := out.push (7, s!"refine {h}.trans ?_")
        if type.getArg! 3 == b then out := out.push (7, s!"refine {if about == some ``LT.lt then "lt_of_le_of_lt" else "le_trans"} ?_ {h}")
    else if p.head.isSome && p.head == about && type.isApp && target.isApp && type.getAppNumArgs > 1 && env.contains (p.head.get! ++ `trans) then
      if type.appFn!.appArg! == target.appFn!.appArg! then out := out.push (7, s!"refine {h}.trans ?_")
      if type.appArg! == target.appArg! then out := out.push (7, s!"refine .trans ?_ {h}")
  out := (out ++ (← reversed about)).push (5, lookThrough)
  -- What the form of the goal asks for.
  let opened ← try withReducibleAndInstances (whnf target) catch _ => pure target
  let opened ← if opened.isForall || opened.isAppOf ``And then pure opened
    else try whnfCore ((← unfoldDefinition? target).getD target) catch _ => pure target
  if opened.isForall then
    out := out.push (if about == some ``Not then 4 else 8, s!"intro {" ".intercalate ((freshNames opened lctx).map toString).toList}")
  else if opened.isAppOf ``And then out := out.push (8, "refine ⟨?_, ?_⟩")
  if target.isAppOf ``Iff then out := out.push (9, "constructor")
  if target.isAppOf ``Or then out := out ++ #[(12, "left"), (12, "right")]
  if target.isAppOf ``Exists then out := out.push (12, "apply Exists.intro")
  if let some name := about then
    if isStructure env name && !target.isAppOf ``Exists then out := out.push (13, "constructor")
  if let some (a, b) := sides? then
    let same := (headOf a).isSome && headOf a == headOf b
    if about == some ``Eq then
      if (← whnfR (target.getArg! 0)).isForall then out := out.push (9, s!"funext {lctx.getUnusedName `x}")
      out := out.push (12, s!"ext {lctx.getUnusedName `x}")
    if same && about != some ``Iff then out := out.push (10, if about == some ``Eq then "congr 1" else "gcongr")
    if same && about == some ``Iff then out := out.push (12, "congr! 1")
    if about != some ``Iff && any [``HAdd.hAdd, ``HMul.hMul, ``HSub.hSub, ``HPow.hPow, ``Neg.neg] then
      out := out.push (17, "ring_nf")
      if any [``HDiv.hDiv, ``Inv.inv] then out := out.push (13, "field_simp")
  if any [``Nat.cast, ``Int.cast, `Rat.cast] then out := out.push (11, "push_cast")
  if any [``ite, ``dite] then out := out.push (9, "split_ifs")
  if any [``OfNat.ofNat] then out := out.push (12, "norm_num")
  -- What the lemmas say.
  let mut data := #[]
  let mut here := #[]
  for d in lctx do
    if d.isImplementationDetail || d.userName.hasMacroScopes then continue
    let some head := headOf (← instantiateMVars d.type) | continue
    here := here.push (d.userName, head)
    unless [``Nat, ``Int, `Real, `Set, `Finset, `Rat, `Complex].contains head || (← isProp d.type) do data := data.push (d.userName, head)
  let facts := given.filterMap fun (d, type) => (headOf type.getForallBody).map (d.userName, ·)
  -- Several at once, as people do: those that rewrite something here.
  let rules := (lemmas.filter fun p => match p.sides with | some (some left, _) => there.contains left | _ => false).toList.map (·.text)
  let some' (n : Nat) := ", ".intercalate (rules.take n)
  if rules.length > 1 then
    out := out.push (10, s!"simp [{some' 3}]")
    if rules.length > 3 then out := out.push (12, s!"simp [{some' 8}]")
  if !rules.isEmpty then
    for (d, type) in given do
      if (headOf (← instantiateForallBody type)) == about then out := out.push (11, s!"simpa [{some' 4}] using {d.userName}")
    for p in (lemmas.filter fun p => p.head.isSome && p.head == about).toList.take 5 do
      let others := (rules.filter (· != p.text)).take 4
      unless others.isEmpty do out := out.push (13 + p.cost, s!"simpa [{", ".intercalate others}] using {p.text} ..")
  for p in lemmas do
    out := out ++ (← uses p about there target)
    let fits := p.head.isSome && p.head == about
    if fits then out := out ++ (p.filled here).map fun text => (9 + p.cost, s!"apply {text}")
    if let some text := p.applied facts then
      out := out.push (if fits then (10 + p.cost, s!"simpa using {text}") else (13 + p.cost, s!"have {lctx.getUnusedName `fact} := {text}"))
    for (d, type) in given do
      if let some (left, _) := p.sides then
        if left.any type.getUsedConstantsAsSet.contains then out := out.push (15 + p.cost, s!"rw [{p.text}] at {d.userName}")
      if let some (name, _) := p.needs.find? fun (_, need) => headOf type == some need && need != ``Eq then
        out := out.push (15 + p.cost, s!"have {lctx.getUnusedName `fact} := {p.text} ({name} := {d.userName})")
    for (x, head) in data do
      if let some (name, _) := p.needs.find? fun (_, need) => head == need then
        out := out.push (16 + p.cost, s!"have {lctx.getUnusedName `fact} := {p.text} ({name} := {x})")
        if env.contains (head ++ `symm) then out := out.push (17 + p.cost, s!"have {lctx.getUnusedName `fact} := {p.text} ({name} := {x}.symm)")
  -- What the definitions in it say.
  let mut i := 0
  for name in there do
    if let some (.defnInfo _) := env.find? name then
      unless env.isProjectionFn name || (← isInstance name) || (← isReducible name) || isHelper name do
        let text ← written name
        out := out ++ #[(13 + i, s!"unfold {text}"), (13 + i, s!"simp [{text}]")]
        i := i + 1
  -- What the variables are made of.
  for d in lctx do
    if d.isImplementationDetail || d.isLet || d.userName.hasMacroScopes || !target.containsFVar d.fvarId then continue
    let type ← whnfR (← instantiateMVars d.type)
    let some name := headOf type | continue
    if ← isProp type then continue
    let x := d.userName
    if name == ``Nat then
      out := out.push (15, s!"induction {x} with | zero => ?_ | succ {x} {lctx.getUnusedName `ih} => ?_")
    else if let some (.inductInfo v) := env.find? name then
      let parts := if isStructure env name then (getStructureFields env name).size else 0
      unless v.ctors.length > 4 || parts > 2 do out := out.push (14, s!"cases {x}")
  return out
where
  /-- What a variable is good for when it is turned around: an equivalence, a path, an equation. -/
  reversed (about : Option Name) : MetaM (Array (Nat × String)) := do
    let some name := about | return #[]
    if !(← getEnv).contains (name ++ `symm) then return #[]
    return ((← getLCtx).foldl (init := #[]) fun out d =>
      if !d.isImplementationDetail && !d.userName.hasMacroScopes && headOf d.type == some name then out.push (7, s!"exact {d.userName}.symm") else out)
  instantiateForallBody (e : Expr) : MetaM Expr := do
    let mut e := e
    while e.isForall do e := e.bindingBody!.consumeMData
    return e
  /-- Applying it, or rewriting with it. -/
  uses (p : Premise) (about : Option Name) (there : NameSet) (target : Expr) : MetaM (Array (Nat × String)) := do
    let mut out := #[]
    if p.head.isSome && p.head == about then
      out := out ++ #[(8 + p.cost, s!"apply {p.text}"), (12 + p.cost, s!"simpa using {p.text} .."), (20 + p.cost, s!"convert {p.text} using 1")]
      if about == some ``LE.le then out := out.push (14 + p.cost, s!"refine ({p.text} ..).trans ?_")
    if (p.head == some ``LE.le || p.head == some ``LT.lt) && (about == some ``LE.le || about == some ``LT.lt) then
      out := out.push (15 + p.cost, s!"grw [{p.text}]")
    if let some (left, right) := p.sides then
      if left.any there.contains then
        out := out ++ #[(8 + p.cost, s!"rw [{p.text}]"), (11 + p.cost, s!"simp [{p.text}]"), (13 + p.cost, s!"simp only [{p.text}]")]
      if right.any there.contains then out := out ++ #[(11 + p.cost, s!"rw [← {p.text}]"), (20 + p.cost, s!"simp only [← {p.text}]")]
      if p.isIff then
        if right.isSome && right == about then out := out.push (10 + p.cost, s!"apply {p.text}.mp")
        if left.isSome && left == about then out := out.push (11 + p.cost, s!"apply {p.text}.mpr")
    if p.head == some ``Not || p.head == some ``Ne then
      if target.isConstOf ``False then out := out.push (9 + p.cost, s!"apply {p.text}")
    return out

/-- What a tactic for the first goal leads to. None when it fails. Each goal more has its
price, and so has a goal that grew. -/
def Reached.after? (r : Reached) (stop : IO.CancelToken) (tactic : String) (cost heartbeats : Nat) :
    MetaM (Option Reached) := do
  r.state.restore
  let g :: rest := r.goals | return none
  let size (g : MVarId) : MetaM Nat := do (← instantiateMVars (← g.getType)).numObjs
  let before ← size g
  let some new ← step? stop g tactic heartbeats | return none
  let grown := (← new.mapM size).foldl max 0 / (before + 20)
  return some { r with
    cost := cost + 6 * (new.length - 1) + (if grown > 1 then 3 * Nat.log2 grown else 0)
    goals := new ++ rest, state := ← Meta.saveState, moves := { tactic, left := new.length } :: r.moves }


/-- What a kind of step costs more because it is slow here, unless it is worth it. -/
def Search.slow (s : Search) (tactic : String) : BaseIO Nat := do
  let some (tried, closed, work) := (← s.record.get)[(tactic.splitOn " ").headD ""]? | return 0
  return 3 * Nat.log2 (max 1 (10 * work / (tried + 8 * closed + 2)))

/-- `Reached.after?`, with a note of how it went. -/
def Search.try? (s : Search) (r : Reached) (tactic : String) (cost heartbeats : Nat) : MetaM (Option Reached) := do
  let began ← IO.getNumHeartbeats
  let next ← r.after? s.stop tactic cost heartbeats
  let work := ((← IO.getNumHeartbeats) - began) / 1000000
  let closed := match next with | some n => decide (n.goals.length < r.goals.length) | none => false
  s.record.modify (·.alter ((tactic.splitOn " ").headD "") fun old =>
    let (tried, done, all) := old.getD (0, 0, 0)
    some (tried + 1, done + closed.toNat, all + work))
  return next

/-- Nothing is left: these moves are a proof, if they also work in one go. -/
def Search.close (s : Search) (moves : List Move) : IO Unit := do
  let moves := moves.reverse
  for text in ["\n".intercalate (outline moves).1, "\n".intercalate (moves.map (·.tactic))] do
    let tried ← s.goal.attempt { s.limits with seconds := s.limits.seconds * 3 } text s.stop
    if tried.ok then return ← s.found.modify (·.or (some tried))

/-- See what can be done with the first goal of a state. -/
partial def Search.look (s : Search) (lemmas : Array Premise) (r : Reached) : MetaM Unit := do
  r.state.restore
  let goals ← r.goals.filterM fun g => return !(← g.isAssignedOrDelayedAssigned)
  let mut duties := r.duties
  repeat
    let d :: others := duties | break
    if d.after < goals.length then break
    d.done.set true
    duties := others
  let g :: rest := goals | s.close r.moves
  let key ← fingerprint goals
  if ← s.seen.modifyGet fun seen => (seen.contains key && !r.moves.isEmpty, seen.insert key) then return
  let now ← see g
  -- Nothing depends on how a statement is proved, so one proof is enough.
  let alone := now.known && (← isProp now.target)
  if alone && !rest.isEmpty && duties.head?.map (·.after) != some rest.length then
    duties := { after := rest.length, done := ← IO.mkRef false } :: duties
  let r := { r with goals, duties, state := ← Meta.saveState }
  g.withContext do
    let others ← rest.anyM fun g => g.withContext do isProp (← instantiateMVars (← g.getType))
    if let some tactic ← obvious? now others then
      if let some next ← s.try? r tactic (r.cost + 1) 10000 then
        return ← s.look lemmas { next with cost := r.cost + 1, duties := if tactic == "rotate_left" then [] else next.duties }
    -- All of this was tried on the whole goal before.
    unless r.moves.isEmpty do
      for tactic in ← quick now do
        if ← s.stop.isSet then return
        if let some next ← s.try? r tactic (r.cost + 1) 5000 then
          if next.goals.length < goals.length then
            let next := { next with moves := match next.moves with | m :: ms => { m with tactic := if tactic == "ring1" then "ring" else tactic } :: ms | [] => [] }
            if alone then return ← s.look lemmas next
            s.waiting.modify (·.add next.cost next "")
    r.state.restore
    let mut all := (if r.moves.isEmpty then grinding lemmas else strong now lemmas) ++ (← movesFor now lemmas)
    -- What helped with goals like this one, and at the beginning whole proofs.
    let here := (← getLCtx).foldl (init := #[]) fun here d =>
      if d.isImplementationDetail || d.userName.hasMacroScopes then here else here.push (d.userName, nature d.type)
    let origin := s.goal.ctx.parentDecl?.getD .anonymous
    let known := s.experience.recall now.about now.there here origin
    if r.moves.isEmpty then all := all ++ (known true 40).mapIdx fun i text => (1 + Nat.log2 (i + 1), text)
    all := all ++ (known false 12).mapIdx fun i text => (5 + 2 * Nat.log2 (i + 1), text)
    let extra := if now.known then 0 else 6
    -- Rewriting comes in chains.
    let chain := match r.moves with | m :: _ => m.tactic.startsWith "rw [" | [] => false
    all ← all.mapM fun (cost, tactic) => return (cost + (← s.slow tactic), tactic)
    s.waiting.modify fun w => all.foldr (init := w) fun (cost, tactic) w =>
      w.add (r.cost + cost + extra - (if chain && tactic.startsWith "rw [" then 2 else 0)) r tactic

/-- Take a step whose turn has come. -/
def Search.take (s : Search) (lemmas : Array Premise) (cost : Nat) (r : Reached) (tactic : String) : MetaM Unit := do
  if tactic.isEmpty then return ← s.look lemmas r
  if tactic == lookThrough then
    discard <| IO.wait s.library
    r.state.restore
    let g :: _ := r.goals | return
    let began ← IO.getNumHeartbeats
    let all ← fitting s.stop g
    let work := ((← IO.getNumHeartbeats) - began) / 1000000
    s.record.modify (·.alter lookThrough fun old => let (tried, done, all) := old.getD (0, 0, 0); some (tried + 1, done, all + work))
    return ← s.waiting.modify fun w => all.foldr (init := w) fun (more, tactic) w => w.add (cost + more) r tactic
  -- These finish the goal or are of no use.
  let finishes := ["exact?", "grind", "aesop", "linarith", "nlinarith"].contains ((tactic.splitOn " ").headD "")
  if tactic == "exact?" then discard <| IO.wait s.library
  -- When the library has the lemma, `exact?` finds it soon.
  let limit := if tactic == "exact?" then 3000 else if finishes || tactic.contains '\n' then 20000 else 10000
  let some next ← s.try? r tactic cost limit | return
  if finishes && next.goals.length ≥ r.goals.length then return
  if tactic.endsWith "?" then
    -- What it found takes its place.
    for m in (← Core.getMessageLog).toArray do
      let text := suggested (← m.data.toString)
      if text.isEmpty then continue
      if let some next ← s.try? r text cost 20000 then
        if next.goals.length < r.goals.length then return ← s.look lemmas next
    return
  -- What is left after `simp` is not always simpler.
  let price := next.cost + (if tactic == "simp" && next.goals.length ≥ r.goals.length then 3 else 0)
  if price > cost then s.waiting.modify (·.add price { next with cost := price } "") else s.look lemmas next

/-- Take up the best of what is waiting, again and again. -/
partial def Search.work (s : Search) (lemmas : Array Premise) : IO Unit := do
  repeat
    if (← s.stop.isSet) || (← s.found.get).isSome || (← IO.monoMsNow) > s.deadline then break
    if s.limits.work > 0 && (← s.spent.get) > s.limits.work * 1000000 then break
    s.working.modify (· + 1)
    let next ← s.waiting.modifyGet Waiting.next
    if let some (cost, r, tactic) := next then
      unless ← r.duties.anyM (·.done.get) do
        let turn ← s.taken.modifyGet fun n => (n, n + 1)
        let began ← IO.getNumHeartbeats
        try
          s.goal.run 0 (stop := some s.stop) fun _ => do
            -- Threads continue what others began: what they make must not have the same names.
            setNGen { namePrefix := .num `_search turn }
            s.take lemmas cost r tactic
        catch e => s.problem.set (toString e)
        let ended ← IO.getNumHeartbeats
        s.spent.modify (· + (ended - began))
    s.working.modify (· - 1)
    if next.isNone then
      if (← s.working.get) == 0 then break
      IO.sleep 5

/-- Search for a proof with these lemmas. -/
def Goal.search (goal : Goal) (limits : Limits) (names : Array String) (experience : Experience) (stop : IO.CancelToken) :
    IO Attempt := do
  let deadline := (← IO.monoMsNow) + limits.total * 1000
  let (lemmas, root) ← goal.run 100000 fun g => do
    let root : Reached := { cost := 0, goals := [g], state := ← Meta.saveState }
    let easy := (← mkFreshExprMVar (mkConst ``True)).mvarId!
    let lemmas ← (← premisesOf names).mapM fun p =>
      return { p with grinds := (← step? stop easy s!"grind only [{p.text}]" 1000).isSome }
    root.state.restore
    return (lemmas, root)
  let library ← IO.asTask (goal.run 0 fun _ => discard <| LibrarySearch.libSearchFindDecls (mkConst ``True)) .dedicated
  let s : Search := { goal, limits, library, experience, waiting := ← IO.mkRef (Waiting.add {} 0 root ""), seen := ← IO.mkRef {}, working := ← IO.mkRef 0, taken := ← IO.mkRef 0, spent := ← IO.mkRef 0
                      record := ← IO.mkRef {}
                      found := ← IO.mkRef none, problem := ← IO.mkRef "", deadline, stop }
  let threads ← (Array.range limits.jobs).mapM fun _ => IO.asTask (s.work lemmas) .dedicated
  -- A step that hangs must not hold up the others.
  while !(← threads.allM (IO.hasFinished ·)) && (← s.found.get).isNone && (← IO.monoMsNow) < deadline + 5000 do IO.sleep 5
  stop.set
  if let some proof ← s.found.get then return proof
  return { tactic := "search", ok := false, error := s!"nothing after {← s.taken.get} steps. {← s.problem.get}" }

/-! ### Requests -/

/--
Report what a file contains: messages, top-level commands and every `sorry`
with its goals. `tactics` are tried at each `sorry` until one closes all its
goals, and so are the `[index, [tactic, ...]]` pairs in `scripts`, each at its own
gap. `tries` has the same form, but all of those are tried. When nothing helps, look
for a proof in small steps with the lemmas in `premises` (`[[index, [name, ...]]]`, the most
promising first), and with what was done in the file and in the proofs of other theorems,
given as `related` (`[[index, [[name, [[namespace, ...], text]], ...]]]`, with what was open
there and the source): for `search` seconds, or until `work` million heartbeats are used up.
With `refute`, search that many cases for values that make an open goal false;
with `vacuous`, look for contradictions among its hypotheses, and write out what
a gap claims as one statement.
Some tactics bring the whole process down. So that they can be found, `log` names
a file that gets a line whenever an attempt starts or ends; what `skip` names
(`[[index, ["tactic", …]]]`) is left out.
`within` (byte ranges) and `decl` (a name) limit all of this to some gaps. In a
file with errors nothing is tried.
-/
unsafe def scan (cache : Cache) (request : Json) : IO Json := do
  let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
  let fileName := (request.getObjValAs? String "name").toOption.getD path
  let tactics := (request.getObjValAs? (Array String) "tactics").toOption.getD #[]
  let tries := (request.getObjValAs? (Array (Nat × Array String)) "tries").toOption.getD #[]
  let scripts := (request.getObjValAs? (Array (Nat × Array String)) "scripts").toOption.getD #[]
  let premises := (request.getObjValAs? (Array (Nat × Array String)) "premises").toOption.getD #[]
  let searching := (request.getObjValAs? Nat "search").toOption.getD 0
  let work := (request.getObjValAs? Nat "work").toOption.getD 0
  let related := (request.getObjValAs? (Array (Nat × Array (String × Array String × String))) "related").toOption.getD #[]
  let within := (request.getObjValAs? (Array (Nat × Nat)) "within").toOption
  let decl := (request.getObjValAs? String "decl").toOption
  let limits : Limits := {
    heartbeats := (request.getObjValAs? Nat "heartbeats").toOption.getD 100000
    seconds := (request.getObjValAs? Nat "seconds").toOption.getD 20
    jobs := max 1 ((request.getObjValAs? Nat "jobs").toOption.getD 1)
    total := (request.getObjValAs? Nat "total").toOption.getD 1000000 }
  let fuel := (request.getObjValAs? Nat "refute").toOption.getD 0
  let vacuous := (request.getObjValAs? Bool "vacuous").toOption.getD false
  let roots := ((request.getObjValAs? (Array String) "own").toOption.getD #[]).map String.toName
  let log := (request.getObjValAs? String "log").toOption
  let skip := (request.getObjValAs? (Array (Nat × Array String)) "skip").toOption.getD #[]
  let opts ← parseOptions (request.getObjValD "options")
  let input ← IO.FS.readFile path
  let (steps, messages) ← elaborate cache input fileName opts
  let sites := steps.flatMap findSites
  let clean := !messages.hasErrors
  let mut sorries := #[]
  for h : i in [0:sites.size] do
    let site := { sites[i] with goals := ← sites[i].goals.mapM (·.outside) }
    let mut isProof := !site.goals.isEmpty
    for g in site.goals do
      isProof := isProof && (← g.isProof)
    let mut attempts := #[]
    let mut refutation := Json.null
    let mut times := #[]
    let mut contradiction := Json.null
    let mut statement := Json.null
    let skipped := skip.flatMap fun (j, those) => if i == j then those else #[]
    let logged {α : Type} (what : String) (run : IO α) : IO α := do
      note log "start" i what
      try run finally note log "end" i what
    if isProof && clean then
      for (j, own) in tries do
        if i == j then
          for tactic in own do
            attempts := attempts.push (← if skipped.contains tactic then pure { tactic, ok := false, error := "Lean crashed" }
              else logged tactic (tryAt site limits tactic))
      if (within.map fun rs => rs.any fun (a, b) => a ≤ site.start && site.start < b).getD true
          && (decl.map (named site.decl)).getD true then
        if !attempts.any (·.ok) then
          let own := (scripts.find? (·.1 == i)).map (·.2)
          let chosen := (own.getD #[] ++ tactics).filter (!skipped.contains ·)
          let (found, took) ← firstThatWorks limits chosen fun stop t =>
            -- A search through the whole library needs more time than one tactic, and
            -- so does a long proof, which was written for this goal only.
            let times := if t.endsWith "?" then 5 else if t.length > 2500 then 3 else 1
            logged t <| solveAt site { limits with seconds := limits.seconds * times } t stop
          attempts := attempts ++ found.toArray
          times := took
        if let #[g] := site.goals then
          if searching > 0 && !attempts.any (·.ok) && !skipped.contains "search" then
            let names := ((premises.find? (·.1 == i)).map (·.2)).getD #[]
            let similar := ((related.find? (·.1 == i)).map (·.2)).getD #[]
            attempts := attempts.push <| ← logged "search" do
              let elsewhere := similar.flatMap fun (name, opened, text) => Example.fromElsewhere g name.toName opened text
              g.search { limits with total := searching, work } names (learn input.toUTF8 steps site.start elsewhere.reverse) (← IO.CancelToken.new)
        if vacuous then
          if let #[g] := site.goals then
            statement := Lean.toJson (← g.statement limits)
        if vacuous && !skipped.contains "contradictions" then
          for g in site.goals do
            if let some tactic ← logged "contradictions" (g.vacuous limits) then
              contradiction := tactic
              break
        -- Only worth asking about gaps nothing could close.
        if fuel > 0 && !attempts.any (·.ok) && !skipped.contains "counterexamples" then
          for g in site.goals do
            if let some r ← logged "counterexamples" (g.refute limits fuel) then
              refutation := r.toJson
              break
    sorries := sorries.push <| Json.mkObj [
      ("start", site.start), ("stop", site.stop), ("tactic", site.isTactic),
      ("decl", site.decl.toString), ("proof", isProof),
      ("goals", Lean.toJson (← site.goals.mapM (·.pretty))),
      ("parts", .arr (← site.goals.mapM (·.parts))),
      ("own", .arr (← site.goals.mapM (·.own roots))),
      ("attempts", .arr (attempts.map (·.toJson))), ("refutation", refutation),
      ("contradiction", contradiction), ("statement", statement),
      ("times", .mkObj (times.toList.map fun (tactic, ms) => (tactic, ms)))]
  let commands := steps.filterMap fun { stx, .. } => do
    let r ← stx.getRange?
    return Json.mkObj [("start", r.start.byteIdx), ("stop", r.stop.byteIdx),
      ("kind", stx.getKind.toString)]
  return Json.mkObj [
    ("messages", ← messagesJson messages), ("theorems", .arr (if sites.isEmpty then #[] else stated steps)),
    ("commands", .arr commands), ("sorries", .arr sorries)]
where
  note (log : Option String) (mark : String) (site : Nat) (what : String) : IO Unit := do
    if let some file := log then
      let h ← IO.FS.Handle.mk file .append
      h.putStr s!"{(Json.arr #[mark, site, what]).compress}\n"
      h.flush
  /-- A gap can stand for several goals: the tactic has to deal with each. -/
  tryAt (site : Site) (limits : Limits) (tactic : String)
      (stop : Option IO.CancelToken := none) : IO Attempt := do
    let mut merged : Attempt := { tactic, ok := true }
    for g in site.goals do
      let a ← g.attempt limits tactic stop
      merged := { merged with
        ok := merged.ok && a.ok, sketch := (merged.ok || merged.sketch) && (a.ok || a.sketch)
        goals := merged.goals ++ a.goals, error := merged.error ++ a.error
        suggestions := merged.suggestions ++ a.suggestions }
      unless a.ok || a.sketch do break
    return { merged with sketch := merged.sketch && !merged.ok }
  /-- The same, but a search such as `exact?` is replaced by what it found. -/
  solveAt (site : Site) (limits : Limits) (tactic : String) (stop : IO.CancelToken) : IO Attempt := do
    let a ← tryAt site limits tactic stop
    unless a.ok && tactic.endsWith "?" do return a
    for text in a.suggestions.map suggested do
      let b ← tryAt site limits text stop
      if b.ok then return b
    return { a with ok := false, error := "what it found does not work" }

/-! ### Names -/

/-- The state after the imports of the file in a request. -/
unsafe def importsOf (cache : Cache) (request : Json) : IO Command.State := do
  let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
  let input ← IO.FS.readFile path
  let opts ← parseOptions (request.getObjValD "options")
  return (← start cache input (Parser.mkInputContext input path) opts).1

/-- The modules that the imports of a file bring. With `modules`, write every
theorem and definition of those to `out`, one per line: its name and, for a
theorem, the parts of what it says and takes for granted, what its proof cites, and
its first and last line. A line `> Module` comes before what each of them has. -/
unsafe def names (cache : Cache) (request : Json) : IO Json := do
  let header := (← importsOf cache request).env.header
  let .ok wanted := request.getObjValAs? (Array String) "modules"
    | return Json.mkObj [("modules", Lean.toJson (header.moduleNames.map toString))]
  let .ok out := request.getObjValAs? String "out" | throw <| .userError "missing out"
  let env := (← importsOf cache request).env
  let wanted := wanted.foldl (init := ({} : Std.HashSet String)) (·.insert ·)
  let modules := (header.moduleNames.zip header.moduleData).filter (wanted.contains <| toString ·.1)
  let tasks ← (Array.range 8).mapM fun i => IO.asTask do
    let mut s : Parts := {}
    let mut lines := #[]
    for h : k in [i : modules.size : 8] do
      let (module, data) := modules[k]'h.2.1
      lines := lines.push s!"> {module}"
      for info in data.constants do
        let name := info.name
        if (info matches .thmInfo _ | .defnInfo _ | .axiomInfo _) && !name.isInternalDetail && !isPrivateName name then
          let mut line := name.toString
          unless info matches .defnInfo _ do
            let ((says, given), s') := Parts.ofTheorem env info.type s
            s := s'
            let place := match declRangeExt.find? env name (level := .server) <|> declRangeExt.find? env name with
              | some r => s!"{r.range.pos.line} {r.range.endPos.line}"
              | none => ""
            line := s!"{line}\t{" ".intercalate says.toList}\t{" ".intercalate given.toList}\t{listed (cites env info)}\t{place}"
          lines := lines.push line
    return lines
  IO.FS.withFile out .write fun h => do
    for task in tasks do
      for line in ← IO.ofExcept (← IO.wait task) do h.putStrLn line
  return Json.mkObj [("out", out)]

/-- The signatures of `names`, as Lean prints them: of the imports, and of the file itself. -/
unsafe def signatures (cache : Cache) (request : Json) : IO Json := do
  let wanted := (request.getObjValAs? (Array String) "names").toOption.getD #[]
  let mut state ← importsOf cache request
  let find? (env : Environment) (name : String) : Option Name :=
    [name.toName, mkPrivateName env name.toName].find? env.contains
  if wanted.any fun name => (find? state.env name).isNone then
    let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
    let fileName := (request.getObjValAs? String "name").toOption.getD path
    let (steps, _) ← elaborate cache (← IO.FS.readFile path) fileName (← parseOptions (request.getObjValD "options"))
    state := (steps.back?.map (·.after)).getD state
  let context : Core.Context := { fileName := "names", fileMap := default, options := state.scopes.head!.opts }
  let mut found := []
  for name in wanted do
    if let some full := find? state.env name then
      let show' : MetaM String := return (← PrettyPrinter.ppSignature full).fmt.pretty 1000
      if let .ok (text, _) ← (show'.run'.toIO context { env := state.env }).toBaseIO then
        found := (name, Json.str text) :: found
  return Json.mkObj [("signatures", .mkObj found)]

/-! ### Watching a proof -/

/-- Named theorem and axiom constants in the proof terms assigned to input goals.
This includes lemmas introduced by automation. Leave unassigned goals alone. -/
def stepPremises (ctx : ContextInfo) (i : TacticInfo) : Array Json := Id.run do
  let mut seen : NameSet := {}
  let mut out := #[]
  for goal in i.goalsBefore do
    let some proof := i.mctxAfter.getExprAssignmentCore? goal | continue
    let proof := (instantiateMVarsCore i.mctxAfter proof).1
    for c in proof.getUsedConstants do
      if seen.contains c then continue
      seen := seen.insert c
      let some info := ctx.env.find? c | continue
      let kind := kindOf info
      if kind != "theorem" && kind != "axiom" then continue
      let mod := (ctx.env.getModuleIdxFor? c).bind fun j => ctx.env.header.moduleNames[j.toNat]?
      out := out.push <| Json.mkObj [
        ("name", (privateToUserName c).toString), ("kind", kind),
        ("module", Lean.toJson (mod.map toString)), ("line", Lean.toJson (lineOf ctx.env c))]
  return out

/-- Every tactic of every proof of a file as it was written, in source order, with
the goals before it, and what is left when a proof ends. `within` and `decl` limit
this to some declarations. -/
unsafe def steps (cache : Cache) (request : Json) : IO Json := do
  let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
  let within := (request.getObjValAs? (Array (Nat × Nat)) "within").toOption
  let decl := (request.getObjValAs? String "decl").toOption
  let opts ← parseOptions (request.getObjValD "options")
  let (commands, messages) ← elaborate cache (← IO.FS.readFile path) path opts
  let mut proofs := #[]
  for command in commands do
    let some range := command.stx.getRange? | continue
    let written := (tacticBlocks command.stx).flatten.filterMap sourceRange?
    let mut found : Std.HashMap (Nat × Nat) (ContextInfo × TacticInfo) := {}
    for tree in command.after.infoState.trees do
      -- A tactic that is a macro has its expansion inside it: the outer one comes first.
      found := tree.foldInfo (init := found) fun ctx info found =>
        match info with
        | .ofTacticInfo i => match sourceRange? i.stx with
          | some r => if written.contains r then found.insertIfNew r (ctx, i) else found
          | none => found
        | _ => found
    let goals (ctx : ContextInfo) (mctx : MetavarContext) (those : List MVarId) : IO (Array String) :=
      those.toArray.mapM fun g =>
        Goal.pretty { ctx := { ctx with mctx }, before := command.before.env, open' := pure g }
    let ordered := found.toArray.qsort fun ((a, b), _) ((c, d), _) => a < c || (a == c && b > d)
    let some first := ordered[0]? | continue
    let name := first.2.1.parentDecl?.getD .anonymous
    unless (decl.map (named name)).getD true
        && (within.map fun rs => rs.any fun (a, b) => a < range.stop.byteIdx && range.start.byteIdx < b).getD true do continue
    let mut shown := #[]
    let mut last := first
    for step in ordered do
      let ((start, stop), ctx, i) := step
      shown := shown.push <| Json.mkObj [("start", start), ("stop", stop),
        ("premises", .arr (stepPremises ctx i)),
        ("goals", Lean.toJson (← goals ctx i.mctxBefore i.goalsBefore))]
      if stop > last.1.2 then last := step
    let (_, ctx, i) := last
    proofs := proofs.push <| Json.mkObj [
      ("decl", (privateToUserName name).toString), ("start", range.start.byteIdx), ("stop", range.stop.byteIdx),
      ("steps", .arr shown), ("left", Lean.toJson (← goals ctx i.mctxAfter i.goalsAfter))]
  return Json.mkObj [("messages", ← messagesJson messages), ("proofs", .arr proofs)]

/-! ### Formatting saved declarations -/

/-- Source positions may change, but a comment must stay with its token. -/
private partial def sameComments : Syntax → Syntax → Bool
  | .node _ _ xs, .node _ _ ys => xs.isEqv ys sameComments
  | a, b =>
    match a.getHeadInfo, b.getHeadInfo with
    | .original l _ r _, .original l' _ r' _ => l.trim == l'.trim && r.trim == r'.trim
    | .original .., _ | _, .original .. => false
    | _, _ => true

/-- The incremental parser can put the entire preceding file on the first token.
That prefix is copied verbatim outside the edit and checked as earlier commands. -/
private def withoutPrefix (stx : Syntax) : Syntax :=
  match stx.getHeadInfo with
  | .original leading pos trailing last =>
    stx.setHeadInfo (.original { leading with startPos := leading.stopPos } pos trailing last)
  | _ => stx

/-- Format the declaration alone, leaving whitespace and comments outside its range in place. -/
private def renderDecl (step : Step) (file : FileMap) (width column : Nat) : IO String := do
  let scope := step.before.scopes.head!
  let ctx : Core.Context := { fileName := "format", fileMap := file, options := scope.opts,
                              currNamespace := scope.currNamespace, openDecls := scope.openDecls }
  let fmt := Lean.PrettyPrinter.formatCommand (withoutPrefix step.stx.unsetTrailing)
  let (layout, _) ← fmt.toIO ctx { env := step.before.env }
  return (layout.pretty width column column).trimAscii.copy

/-- Reparse every command against the environment in which the original was parsed.
Comparing the syntax trees also detects layout-sensitive changes to tactics. -/
private def checkLayout (path source : String) (commands : Array Step) : IO Unit := do
  let inputCtx := Parser.mkInputContext source path
  let (_, initial, headerMessages) ← Parser.parseHeader inputCtx
  if headerMessages.hasErrors then throw <| .userError "invalid header after formatting"
  let mut state := initial
  for step in commands do
    let scope := step.before.scopes.head!
    let (parsed, next, errors) := Parser.parseCommand inputCtx
      { env := step.before.env, options := scope.opts, currNamespace := scope.currNamespace,
        openDecls := scope.openDecls } state {}
    if errors.hasErrors || parsed != step.stx || !sameComments (withoutPrefix parsed) (withoutPrefix step.stx) then
      let line := (inputCtx.fileMap.toPosition state.pos).line
      throw <| .userError s!"formatting would change syntax or comments near line {line}"
    state := next

unsafe def formatDecls (cache : Cache) (request : Json) : IO Json := do
  let .ok path := request.getObjValAs? String "file" | throw <| .userError "missing file"
  let width := (request.getObjValAs? Nat "width").toOption.getD 100
  let selected := (request.getObjValAs? Nat "line").toOption
  let opts ← parseOptions (request.getObjValD "options")
  let source ← IO.FS.readFile path
  let file := FileMap.ofString source
  let (commands, messages) ← elaborate cache source path opts
  if messages.hasErrors then throw <| .userError "cannot format a file with elaboration errors"
  let data := source.toUTF8
  let mut output := ByteArray.empty
  let mut cursor := 0
  let mut lines := #[]
  let mut count : Nat := 0
  for step in commands do
    -- Mathlib and Batteries implement lemma with distinct command parsers.
    unless step.stx.getKind ∈ [``Parser.Command.declaration, `lemma, `Batteries.Tactic.Lemma.lemmaCmd] do continue
    let some range := step.stx.getRange? | throw <| .userError "missing declaration range"
    let pos := file.toPosition range.start
    if let some line := selected then
      unless pos.line ≤ line && line ≤ (file.toPosition range.stop).line do continue
    count := count + 1
    let rendered ← renderDecl step file width pos.column
    if rendered.toUTF8 == data.extract range.start.byteIdx range.stop.byteIdx then continue
    lines := lines.push pos.line
    output := output ++ data.extract cursor range.start.byteIdx ++ rendered.toUTF8
    cursor := range.stop.byteIdx
  if count == 0 || (selected.isSome && count != 1) then
    throw <| .userError "could not locate declarations to format"
  let changed := String.fromUTF8! (output ++ data.extract cursor data.size)
  checkLayout path changed commands
  return Json.mkObj [("source", changed), ("declarations", count), ("changed_lines", Lean.toJson lines)]

unsafe def dispatch (cache : Cache) (request : Json) : IO Json := do
  match request.getObjValAs? String "command" with
  | .ok "scan" => scan cache request
  | .ok "format" => formatDecls cache request
  | .ok "names" => names cache request
  | .ok "signatures" => signatures cache request
  | .ok "inspect" => inspect request
  | .ok "shorten" => shorten cache request
  | .ok "steps" => steps cache request
  | .ok "status" => status request
  | .ok other => throw <| .userError s!"unknown command '{other}'"
  | .error e => throw <| .userError e

end ProverTool

/-- Answer the request in one file by writing another. -/
unsafe def ProverTool.answer (cache : Cache) (requestFile responseFile : String) : IO Unit := do
  let response ← try
      let request ← IO.ofExcept (Json.parse (← IO.FS.readFile requestFile))
      dispatch cache request
    catch e => pure <| Json.mkObj [("error", toString e)]
  IO.FS.writeFile responseFile response.compress

unsafe def main (args : List String) : IO UInt32 := do
  initSearchPath (← findSysroot)
  let cache ← IO.mkRef none
  match args with
  | ["--serve"] =>
    let stdin ← IO.getStdin
    let stdout ← IO.getStdout
    repeat
      -- Nothing to read: the program that asks is gone.
      let [requestFile, responseFile] := (← stdin.getLine).trimAscii.toString.splitOn "\t" | break
      ProverTool.answer cache requestFile responseFile
      stdout.putStrLn "answered"
      stdout.flush
  | [requestFile, responseFile] => ProverTool.answer cache requestFile responseFile
  | _ => IO.eprintln "usage: ProverTool <request.json> <response.json> | --serve"; return 2
  -- Attempts that ran out of time may still be running: do not wait for them.
  IO.Process.exit 0
