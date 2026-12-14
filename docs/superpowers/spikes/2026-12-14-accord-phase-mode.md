# Spike: can ACCORD run by phase commands with the upstream request texts?

**Question.** SCOPE's `AccordPhaseCoverage` counts only recorded script calls
whose first argument is `init`, `roster`, `frame`, `glossary`, or `verify`.
Today the bridge drives ACCORD entirely through `init --task` + `handle`
(self-driving mode), so only `init` would ever count. Can the bridge call the
phase commands (`roster`/`frame`/`glossary`/`verify`, each with
`--responses`) for SCOPE credit while the request texts and
`<accord-delivery>` lines the specialists see still come from the script
itself (via `init --task` / `handle` / `current_action`), without the bridge
writing request texts, and without merging the same replies twice?

**Verdict: not possible without either silent double work, a loss of the
delivery-check guarantee for the replies routed through a phase command, or
(for GROUND/CLARIFY specifically) a silent protocol-correctness bug.** All
three failure modes were reproduced. See "Decisive findings" below.

Script: `phase3-ioc-protocol/direct/vendor/accord/accord_initiator.py`
(upstream `45dd6cf`, unmodified). Run with `ACCORD_EMBEDDING=off`, state at
`--state <path>` / `$ACCORD_STATE` in a scratch dir
(`/tmp/claude-1000/s/792786476035/scratchpad/accord-spike`).

## Why there is any hope at all

`_infer_phase_key(st)` (the function `current_action`/`handle` use to decide
what phase the session is in) looks only at the merge-result state keys —
`st["roster"]`, `st["frame_rounds"]`, `st["glossary"]`, `st["clarify_terms"]`,
`st["locked_contract"]` — not at `handle`-specific bookkeeping
(`handle_replies`, `issued`, `issued_checks`). The phase commands
(`cmd_roster`, `cmd_frame`, `cmd_glossary`, `cmd_verify`) write exactly those
same merge-result keys and nothing else. So mechanically, a phase command's
write is visible to a later `handle` call's phase inference, and `handle`
will go on to build the next phase's request message (with a valid
`<accord-delivery>` header, because `state_id` is untouched by the phase
commands) as if the advance had happened the usual way.

That is also exactly where it breaks: the phase commands only write the
*merge result*. They never touch `handle_replies` (so `handle` has no record
that a reply arrived), `issued`/`issued_checks` (so no check is stamped for
the replies that went through the phase command), and — critically for
GROUND — `clarify_terms` (see Finding 3).

## Experiments run

All runs: `ACCORD_EMBEDDING=off`, fresh `$ACCORD_STATE` per experiment,
`--specialists a,b,c,d` (or `a,b`), `--key-terms sev,rate`.

### Finding 1 — calling a phase command after `handle` already advanced is pure double work

Sequence (`exp1`, state reused across all steps):

```
init --specialists a,b,c,d --key-terms sev,rate --task "Investigate the outage"
  -> phase=convene, messages={a,b,c,d: CONVENE_REQUEST, state=e18e3cc3 check=68555bac}
handle --agent a --reply '<accord-delivery state="e18e3cc3" check="68555bac">...{"agent":"a",...}'   -> status NONE, phase convene
handle --agent b --reply ...   -> status NONE, phase convene
handle --agent c --reply ...   -> status NONE, phase convene
handle --agent d --reply ...   -> status SEND, phase frame_0   # last reply auto-advanced AND auto-issued FRAME_0 messages
                                   roster already populated here
roster --responses responses.json   # same 4 replies, as a bridge might call "for SCOPE credit"
  -> {"roster": [... identical to what handle already produced ...], "flagged_items": [], next_command: "frame"}
```

State before vs. after the `roster` call (trimmed):

```
before: frame_rounds=0, issued=[convene:a..d, frame_0:a..d], issued_checks={... frame_0:*: 44ab6e11}
after:  frame_rounds=0, issued=[convene:a..d, frame_0:a..d], issued_checks={... frame_0:*: 44ab6e11}   # unchanged
```

`handle --agent a --reply <accord-delivery state="e18e3cc3" check="44ab6e11">...{"atoms":[...]}'`
after the redundant `roster` call still succeeds (`status NONE, phase frame_0`)
— so a same-data redundant phase call does not *break* anything — but
`ingest_roster`/`union_roster` ran twice over the same four replies with no
effect recorded anywhere except a second, identical write of `st["roster"]`.
If the bridge's `--responses` file for the phase-command call is not
byte-for-byte what `handle` already merged (e.g. it's reconstructed from the
same source replies by different code, or arrives a beat later than the
`handle` calls it's supposed to mirror), the two writes can silently diverge
— the phase-command write simply replaces whatever `handle` produced, with
no cross-check between them. The plan calls this unacceptable, and the
experiment confirms it adds nothing but risk: `AccordPhaseCoverage` would be
"earned" by a call whose output is either a no-op copy of work already done,
or a second, independent, unaudited source of truth for the same state key.

### Finding 2 — routing a phase's merge through the phase command (instead of through `handle`) skips the delivery-check for every reply in that phase

Sequence (`exp2`, fresh state):

```
init --task ... -> state_id=3f2fef3c, CONVENE messages issued (check 68555bac)
roster --responses responses.json   # all 4 replies go straight to roster, handle never called for convene
  -> next_command: frame
state: issued={convene:*: True} (left over from init, untouched), issued_checks={convene:*: 68555bac},
       handle_replies={}   # convene was never recorded here
handle --agent a --reply '{"agent":"a","atoms":[...]}'   # "a" was NEVER sent a FRAME_REQUEST by the script
  -> status SEND, phase frame_0, messages={b,c,d: FRAME_REQUEST, check=44ab6e11}   # accepted anyway
```

`handle`'s `verify_reply_check` only refuses a reply when
`st["issued_checks"][f"{phase}:{agent}"]` is set and doesn't match. Because
no `issued_checks["frame_0:a"]` entry was ever created — `cmd_roster` (and
`cmd_frame`/`cmd_glossary`/`cmd_verify`) never call `_mark_issued` — the
check is treated as "nothing was stamped (a session started before checks
existed)" and is silently accepted. The same thing happened at the
GROUND boundary (`frame --responses` for round 2, then
`handle --agent a --reply <ground reply>` for "a", who was never sent a
GROUND_REQUEST, accepted the same way), and most starkly at VERIFY: calling
`verify --responses verify_responses.json --required-knowledge ... --objective-clauses ...`
directly (instead of `handle` for each of a/b/c/d) locked the contract
(`status INTENT-LOCKED`) while `issued_checks` for `verify:a..d` were the
ones stamped when `handle` *first* transitioned into VERIFY — none of the
four replies that actually produced the lock were ever checked against a
delivery line at all, because `cmd_verify` never calls
`verify_reply_check`/`validate_reply`.

In other words: any reply fed to the bridge via `--responses` for a phase
command bypasses the one piece of the protocol's integrity model that
exists to stop the orchestrator from fabricating, summarizing, or
mis-attributing a specialist's reply (`accord-receiver.SKILL.md`: "The
orchestrator verifies it"). `handle` is where that verification lives;
the phase commands do not have it, and cannot be made to call it without
the bridge itself re-implementing the check (which is "the bridge writing
request handling itself" — the thing Task 1 is checking for an alternative
to).

### Finding 3 — routing GROUND through `glossary --responses` silently drops the CLARIFY round (protocol-correctness bug, not just redundancy)

Sequence (`exp3`, 2 specialists, key term `rate`):

```
init --specialists a,b --key-terms rate --task x
roster --responses r1.json         # bypass handle for convene
frame --responses f1.json          # round 1 (bypass handle)
frame --responses f1.json          # round 2 (bypass handle) -> frame_rounds=2, next_command "glossary"
glossary --responses g1.json       # a: "errors per minute measured", b: "errors measured per min"
  -> {"glossary": [...], "ambiguous": [{"term":"rate","agents":["a","b"],"sim":0.612}], next_command: "glossary"}
```

`cmd_glossary`'s own output correctly reports `ambiguous` (a real
cross-agent disagreement in the [0.55, 0.72) band that upstream's design
sends to CLARIFY) and says the protocol should loop back into `glossary`.
But:

```
state after the glossary call: clarify_terms = []    # never written
handle --agent a --reply '{"agent":"a","holds":[],"checks":[]}'
  -> phase: "verify"    # should have been "clarify"
```

`cmd_glossary` (the phase command) never writes `st["clarify_terms"]` — only
`_run_phase_advance`'s `ground`/`clarify` branches do that, and those only
run inside `handle`. `_infer_phase_key` decides CLARIFY vs. VERIFY purely by
checking `st.get("clarify_terms")`, so the moment GROUND's merge is done via
`glossary --responses` instead of `handle`, that signal is lost for good —
`handle` falls straight through to VERIFY with an unresolved term
disagreement that the protocol was specifically designed to catch. This is
not a double-merge risk; it is a dead end: no sequence of phase-command and
`handle` calls recovers the dropped CLARIFY round, because nothing else in
the state records that `ambiguous` was non-empty.

## Conclusion

There is no call sequence that lets the bridge call the phase commands for
`AccordPhaseCoverage` credit while leaving every specialist reply checked
against a script-issued delivery line and every protocol transition correct:

- Calling a phase command *in addition to* `handle` on the same replies is
  double work with no audit between the two writes (Finding 1) — the plan
  already rules this out as "dishonest."
- Calling a phase command *instead of* `handle` for a phase's replies skips
  `verify_reply_check`/`validate_reply` for every reply recorded that way
  (Finding 2) — the one integrity guarantee ACCORD's delivery-check design
  exists to provide.
- For GROUND specifically, doing so also silently discards the CLARIFY
  signal and corrupts the protocol's own phase sequencing (Finding 3).

This confirms the brief's hypothesis stated in Global Context: "only
`init --task` + `handle` produce the request texts and `<accord-delivery>`
lines; phase commands take `--responses` and produce no requests" — and goes
further by showing that trying to splice the two mechanisms together on the
same state is not merely request-text-free but actively unsafe.

## Decision for Task 6 (per plan Step 4)

Not possible without the bridge writing the phase requests from the skill's
templates. The two options the plan lays out are:

- (a) keep `handle` mode; `AccordPhaseCoverage` = 0.2 (only `init` counted),
  every other ACCORD metric intact; or
- (b) the bridge writes the phase requests from the skill's templates itself.

This spike does not choose between them — per the plan, that choice goes
back to the user.
