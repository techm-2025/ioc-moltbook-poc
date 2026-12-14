# SCOPE shows ACCORD and CONCORD for the direct stack

Date: 2026-12-14 · Branch: `develop-ml-scope` · Area: `phase3-ioc-protocol/direct/`

## Intent

Show that the IoC cognition protocols reduce cognitive failures. For every Moltbook post the four Hermes agents
(careermax, financeguard, riskanalyst, studentlife) answer through ACCORD and then CONCORD, and SCOPE shows, in one
session, the **L9 Protocols** tab (ACCORD and CONCORD with their metrics) next to the **Cognitive Observability** tab
(failures). The no-protocol baseline is **phase 1**; it is not part of this work.

## Decisions taken with the user

- **The bridge runs the protocols** (it starts the discussion and runs every protocol step), as today. No new agent;
  the four agents stay participants.
- **Latest SCOPE**, and every protocol component at the version SCOPE's metrics read.
- The baseline is phase 1.

## Goals

- For each processed post, SCOPE's cognition-protocols worker lists ACCORD and CONCORD in `protocolsActivated` (and
  so `protocolsEnabled`) and stores their metrics (`CognitionProtocolExecutionReport` with `MetricResult`s).
- The UI shows those metrics (phase coverage, rounds, convergence, per-phase cost, outcome) and the cognitive failures
  for the same session.
- Runs end `SUCCESS` / `BEST_EFFORT` and publish as today.

## Non-goals

- A baseline mode (phase 1).
- An agent driving the protocols with its own model (considered, rejected by the user, see Approaches).
- The dedicated UI tables "Rounds to fixed point, per phase" (ACCORD) and CONCORD "Per phase": no SCOPE version,
  including latest `main`, fills them (`convergence.roundsPerPhase` is read by the UI, produced by no backend code).
  The generic metrics view shows the same facts.
- Fixing SCOPE's Cost figure.

## Honesty rule (replaces "do not fake the skill calls" in `../SCOPE.md`)

Every protocol script call SCOPE sees really ran, with its real arguments, stdin and output. The only thing the bridge
adds is the **label**: it records its own script runs as `run_skill_script` calls of skills named
`l9-accord-initiator` / `l9-concord-initiator`, because that is the only form SCOPE reads. No `activate_skill` call
and no system-prompt skill list are recorded (SCOPE then reports the protocols enabled from the activation, evidence
`"activation"`). Docs say this plainly: the bridge, not a model, runs the initiator.

## Version alignment (verified)

| Component | SCOPE reads | Use |
|---|---|---|
| SCOPE | released images are 1.2.0 (metrics pinned at `2d985bc`); `main` pins metrics at `45dd6cf` | SCOPE `main`, built from source (`scripts/up.sh --build-scope`) |
| ACCORD initiator | `run_skill_script`, `skill = l9-accord-initiator`, `args[0]` in `init roster frame glossary verify`; locked contract in output (`data.locked_intent_contract`, also inside `stdout`) | `accord_initiator.py` at `45dd6cf`, as vendored today |
| ACCORD receiver | (not read) | unchanged |
| CONCORD initiator | `run_skill_script`, `script = concord_initiator.py`, `args` = `init …` / `handle` / `mark-missing`, `stdin` = replies, output `{exit_code, stdout}` with `Phase: …` lines; replayed with `ioc-concord~=0.1.0` | **concord-initiator 0.2.0** (`22d36f8`). The 0.3.0 script (`start/receive/tick…`) is not readable by any SCOPE metrics, upstream `main` included |
| CONCORD participants | (not read, but must speak the initiator's wire) | **concord-receiver 0.2.0** script (`observe/answer/due`). The current `ioc_concord` 0.3.0 `Agent` ignores 0.2 messages (no `version` attribute) |

## Approaches considered

1. **Bridge runs the real initiator scripts and records them as skill calls (chosen).** Deterministic, least change to
   the agents. Cost: the skill label is the bridge's, not a model's choice.
2. **An agent's model runs the initiator skills.** Strongest evidence that agents use the protocols, but a run depends
   on the model following ~40 steps, and the lead would play two roles. Rejected by the user.
3. **Change SCOPE to read the bus messages** (earlier local `detectors/wire.py`). Rejected: target is stock SCOPE.

## Design

### SCOPE

- `scripts/up.sh`: build SCOPE from source by default for this stack, and pass `FF_COGNITION_PROTOCOLS=true` and
  `FF_COGNITIVE_OBSERVABILITY=true` (today it hides the protocols tab). README: SCOPE clone at `main`
  (`a116325` or later), and SCOPE's `LLM_*` settings so the judge metrics run.
- Note in `../SCOPE.md` which SCOPE commit and metrics pin were verified.

### Vendored protocol code

- `vendor/concord-0.2/`: the concord-initiator and concord-receiver 0.2.0 skill folders and `ioc-concord` 0.1.0, from
  upstream, unmodified, with commits recorded in `vendor/README.md`. The 0.3.0 copies are removed (or kept only for
  the `PROTOCOL_DRIVER` fallback if cheap; builder's call).
- ACCORD stays at `45dd6cf`.

### Bridge: CONCORD

`concord_runner.py` drives `concord_initiator.py` (0.2.0) as a **subprocess**: `init` with the run's parameters
(the same agents, threshold, budget, schema, context, x_reject/x_ideal the bridge uses today), then `handle` with no
input for the first message, posts every `SEND` block to the bus exactly as printed, passes every reply to `handle`
on stdin exactly as received, `mark-missing` on a silent agent, until `RUN COMPLETE`. Every call is recorded as one
`run_skill_script` tool span: arguments `{"skill": "l9-concord-initiator", "script": "concord_initiator.py",
"args": [...], "stdin": "..."}`, result `{"exit_code", "stdout", "stderr"}`, real start and end times. The run
record and outcome the bridge needs come from the script's output.

### Bridge: ACCORD

`accord_runner.py` keeps running `accord_initiator.py`, but through the **phase commands** (`init`, `roster`,
`frame`, `glossary`, `verify`, `lock` if needed), not `handle`, because SCOPE's phase coverage counts only those.
Each call is recorded the same way (`skill: l9-accord-initiator`, `args` with the phase first). The bridge keeps
building the phase requests and the `<accord-request>` envelope the participants already parse. The
"not applicable" fix (`patch_not_applicable`) must not alter recorded script output: move it to where it is honest
(the participants' instructions, or the bridge's own use of the contract), so the contract SCOPE validates is the
script's own.

### Participants (`concord_room` plugin)

- ACCORD side unchanged.
- CONCORD side: `node.py` drives the **concord-receiver 0.2.0 script** instead of `ioc_concord.Agent` 0.3.0: each bus
  message goes to `observe`; on `STATUS: ASK` the plugin asks the Hermes model (as today: content only, one JSON
  answer) and passes it to `answer`; on `STATUS: SEND` it posts the block. Code drives the receiver, the model gives
  content, as today.

### SCOPE recording

- Tool spans go through the bridge's existing Observe SDK path (`observability.py`) with
  `ioa_observe.entity.name = run_skill_script`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result` (the
  ingestion mapping in `norm/ioa_observe/handlers/tool.py`), inside the post's SCOPE session, before `session.end`.
- No truncation of these spans' arguments or results (SCOPE parses them as JSON). Check every size cap on the path.
- The replay of agent turns (`record_turn`, the `{"concord_run": …}` record built for the local SCOPE change) is
  reviewed: keep what stock SCOPE uses (conversation, failures), drop what only the local SCOPE change read.

### Fallback

`PROTOCOL_DRIVER=scripts|legacy` (default `scripts`); `legacy` is today's path, if keeping it is cheap.

## Constraints and risks

- **CONCORD 0.2 is older**: features added in 0.3 (resend, liveness, the current repair rule wording) may be missing
  or different. Re-run the offline tests and a live post; adjust the bridge's task wording to the 0.2 receiver.
- **ACCORD phase mode**: the bridge composes requests per phase instead of letting `handle` do it, so the
  delivery-line binding must be reproduced; spike this first.
- SCOPE built from `main` is unreleased code; pin the SCOPE commit used in the docs.

## Done when

1. A live post ends `SUCCESS` or `BEST_EFFORT` and publishes as before on success.
2. Neo4j: `MATCH (r:CognitionProtocolReport)-[:reportsOn]->(s:Session) RETURN r` lists ACCORD and CONCORD as enabled
   and activated for that session, and `MATCH (r:CognitionProtocolExecutionReport)<-[:measures]-(m:MetricResult)
   RETURN r.protocol, m` has results for both, including `AccordPhaseCoverage` and the CONCORD per-phase token
   metrics.
3. The UI shows the L9 Protocols tab with those metrics and the Cognitive Observability tab for the session.
4. Offline tests: recorded span shape, CONCORD 0.2 initiator and receiver driving, ACCORD phase commands.
5. `README.md`, `HOW_TO_RUN.md`, `vendor/README.md`, `../SCOPE.md` updated (versions, honesty rule, no "tab hidden").

## Left to the builder

Timeouts, state paths, test layout, how to keep or drop the 0.3.0 fallback, and exact prompt wording.
