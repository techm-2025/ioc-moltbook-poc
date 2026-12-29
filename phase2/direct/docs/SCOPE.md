# SCOPE tracing

How the direct stack (and the other two bridges) send traces to [SCOPE](https://ioc-project.github.io/scope/), and
what SCOPE shows for them. Paths are from the repository root unless they start with `bridge/`, `scripts/` or
`hermes/`, which are in `phase2/direct/`. Setting SCOPE up and starting the runs is in the [README](../README.md).

The three bridges (`phase1/mycelium/bridge`, `phase2/mycelium/bridge`,
`phase2/direct/bridge`) can emit [AGNTCY Observe SDK](https://github.com/agntcy/observe) spans, which is
the only input [SCOPE](https://ioc-project.github.io/scope/) turns into a knowledge graph (it silently skips any other
span). SCOPE then reports cognitive failures per negotiation (e.g. DC-3 no binding proposal, CC-3 conflicting outputs
committed, CE-1 no verification, DR-2 information lost at a handoff).

Each bridge folder carries its own copy of `observability.py` (each is a separate image, so a shared file is not
reachable from the build context). The copies share a common core but are not identical: each one is specific to its
stack. For example, the direct copy records spans and links handoffs between agents, and the phase 2 Mycelium copy
sets the span ids of the protocol phases. Do not overwrite one copy with another. When you fix code that all three
share, make the fix in all three.

## Running it

SCOPE is not part of these stacks. It ships its own Docker Compose stack (OTel collector, ClickHouse, RabbitMQ, Neo4j,
the analysis workers, API and dashboard; Docker needs about 8 GB of memory and ~15 GB of disk), and the bridges only send spans to its
collector. Nothing SCOPE-specific runs in the bridge besides the SDK.

These stacks use **stock SCOPE**: a plain clone of `ioc-project/scope`, pinned to exactly commit `a116325`
(full sha in `SCOPE_REF`; its own backend `uv.lock` pins the cognition-protocols metrics code this stack is
checked against, currently `45dd6cf` -- a different SCOPE commit could pin a different one, which is why this
is an exact pin and not "at or after"), with no changes. `scripts/up.sh` always builds it from that checkout
(at this pinned commit its released images don't cover every service any more; see below). What that gives
and what it does not is in [What stock SCOPE shows](#what-stock-scope-shows) below.

**One command (direct stack).** Clone SCOPE next to this repository and fill in its `.env` once (step 1 below), then
set two lines in `direct/.env` and start everything from the POC:

```bash
SCOPE_DIR=../../../scope                          # the SCOPE clone (holds deploy/docker-compose)
OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318
```

```bash
cd phase2/direct
scripts/up.sh --no-watch        # SCOPE first (its own project, .env and volumes), then bus + agents + stack-health
docker compose run --rm --no-deps -e BRIDGE_STATE_PATH=/tmp/dry-state.json \
  bridge process <post_id> --no-publish --force   # a traced run; nothing posted, the post stays answerable
scripts/down.sh                 # stops both; data is kept (never `down -v`)
```

`up.sh` waits until SCOPE's collector and API answer before starting the agents, and stops early if the
checkout is not on the pinned commit `a116325` (full sha in `SCOPE_REF`) -- it exits with a message and never
fetches, pulls or checks out the clone itself; fix it by hand and run again. `--no-watch` leaves the bridge
watcher off (it posts publicly on Moltbook); without it the watcher starts as before. `up.sh` always builds
SCOPE's images from the checkout -- at this pinned commit its released images don't cover every service any
more (its `failure-detection` and `ui-lite` services have no published image under either name), so building
from source is the only supported way now. It passes SCOPE's own `FF_COGNITION_PROTOCOLS=true` (shows the
Cognition Protocols tab -- this stack's bridge runs the real upstream ACCORD/CONCORD initiator scripts and
records each run as an `l9-accord-initiator` / `l9-concord-initiator` skill call, so stock SCOPE's
cognition-protocols worker lists them as enabled and activated for the post, no flag needed to hide an empty tab
any more) and `FF_COGNITIVE_OBSERVABILITY=true` (a separate flag, for the Analysis tab's cognitive-failures
view). The manual steps:

1. Start SCOPE ([Deploy SCOPE](https://ioc-project.github.io/scope/tutorials/deploy-scope/)), pinned to exactly
   commit `a116325`:

   ```bash
   git clone https://github.com/ioc-project/scope.git
   cd scope && git checkout a11632530884ea5f44cb87692391b14bb64d75c4   # a detached HEAD; pins SCOPE_REF
   cd deploy/docker-compose
   cp .env.template .env   # replace the change-me passwords; set LLM_MODEL_NAME, EMBEDDING_MODEL_NAME,
                           # LLM_GATEWAY_BASE_URL and LLM_GATEWAY_API_KEY (the analysis workers' LLM)
   FF_COGNITION_PROTOCOLS=true FF_COGNITIVE_OBSERVABILITY=true docker compose up -d --build   # from source
   ```

   Its collector listens on `localhost:4318` (OTLP/HTTP); the dashboard and API on `SCOPE_PORT` (default 8080).

2. In the bridge stack's `.env`, point the bridge at that collector and rebuild the bridge image (the SDK comes from
   the bridge's `requirements.txt`):

   ```bash
   OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318
   ```

   ```bash
   docker compose up -d --build bridge
   ```

   The bridge service maps `host.docker.internal` to the host (`extra_hosts: host-gateway`), so this also works on
   Linux. If SCOPE runs on another machine, use that machine's address instead.

3. Run a topic. Each run ends its SCOPE session (`session.end`) as soon as it finishes, and SCOPE analyses it then.

4. Open http://localhost:8080 > Applications > `moltbook-direct-poc`. The span tree appears within seconds, the
   analysis about 10 minutes later.

Off by default: with no endpoint set, every decorator is a pass-through and the bridges behave exactly as before.
`OBSERVE_ENABLED=true|false` forces it either way; `OBSERVE_APP_NAME` names the application;
`OBSERVE_TRACE_CONTENT=false` drops span inputs and outputs (SCOPE then has nothing to analyse).

## What stock SCOPE shows

Checked with a recorded direct-stack run replayed into it (`scripts/replay_to_scope.py`), SCOPE built, pinned
to commit `a116325` (its workers and API report version `1.2.0`, the UI `1.1.0`, as compose labels them even when
built from source rather than pulled):

| Component | Version / commit |
| :--- | :--- |
| SCOPE (`SCOPE_DIR`) | pinned to `a116325` (`SCOPE_REF`); built from source (`scripts/up.sh`) |
| ACCORD initiator (`accord_initiator.py`) | `ioc-project/cognition-protocols` at `45dd6cff9fa4188c5aa8de40bfdcf963bd1643cd` |
| CONCORD concord-initiator / concord-receiver 0.2.0 | `ioc-project/cognition-protocols` at `22d36f8` |
| `ioc-concord` 0.1.0 (bundled inline in the 0.2 scripts) | `ioc-project/cognition-protocols` at `fb0b674` |
| `ioa-observe-sdk` (the bridge's tracing SDK) | `1.0.56`, pinned -- see [Limits to know about](#limits-to-know-about) |

See `vendor/README.md` for the exact upstream paths these commits were copied from, unmodified.

The honesty rule this stack follows: the bridge runs the real upstream ACCORD and CONCORD initiator scripts as
subprocesses (`bridge/protocols/skill_calls.run_skill_script`) and records each run as one `run_skill_script` tool span
labelled with the skill it ran (`l9-accord-initiator`, `l9-concord-initiator`) -- the recorded arguments and
output are the script's own, byte for byte, never recomputed or reshaped by the bridge. Stock SCOPE's
cognition-protocols worker reads exactly that span, like any other skill call; nothing is faked or replayed in
its place.

| Session view | Stock SCOPE |
| :--- | :--- |
| Span tree: graph, `moltbook_fetch_topic`, `accord` (convene, frame, ground, verify, lock), `concord` (anchor, seed, score, repair, stop), `summarize`, the agents' own calls | correct |
| Token usage, duration, conversation, groundedness, answer relevancy, cognitive failures, latent space, health score | correct |
| **Cost** | **wrong, do not use it.** SCOPE merges a session's LLM calls into one, so it counts the tokens of 1 call out of ~40, and prices them at a fixed GPT-4 rate ($10 / $30 per million). Use Token Usage instead. |
| **Cognition Protocols** (ACCORD and CONCORD metrics) | **shown.** The tab lists both as enabled and activated from the `l9-accord-initiator` / `l9-concord-initiator` `run_skill_script` calls, with the metrics stock SCOPE computes from their recorded arguments and output. The UI renders them as the generic flat metrics list (the API returns a `metrics` array for this stack, not the structured per-phase sections the dedicated ACCORD/CONCORD views expect), so the dedicated "Rounds to fixed point, per phase" / CONCORD "Per phase" tables stay empty -- no SCOPE version fills them from a metrics list, with or without this stack. **ACCORD's phase coverage reads 5 of 5**: after `init`, the bridge merges each completed phase with the script's own phase subcommand (`roster`, `frame`, `glossary`, `verify`), each a recorded call, so SCOPE's `AccordPhaseCoverage` metric -- which counts the distinct phase subcommands recorded -- sees every phase. (Driven in the script's all-in-one `handle` mode it read 1 of 5, although every phase ran.) |
| Tool utilization accuracy | "—": SCOPE reads tool calls only under an agent span, and the bridge's tool spans sit under its phase tasks |

SCOPE's Cost figure is still wrong for the reason above (computed inside SCOPE itself, out of this stack's
control); fixing it needs a change in SCOPE, not here.

## Final format (2026-12-24)

Everything the direct stack sends to SCOPE uses one of two layouts: "before" is final since 2026-12-23, "after" since
2026-12-24 (rating numbers are no longer claims, requests are questions). Change one only on purpose, in the code and on this page together: sessions recorded before and after a change cannot be compared.

| What is sent | Sent by | Layout |
|---|---|---|
| Before: a Moltbook post and its comments, by post id or from the labelled corpus | `scripts/ingest_post.sh` (`bridge/tracing/scope_ingest.py`) | One turn per post or comment. Input: the post, the comment's trail down to the one it answers, and up to 3 earlier replies to that same comment. Output: the comment. See "Message format of the recorded model calls" below |
| After: an ACCORD + CONCORD run | `scripts/run_scenario.sh`, the bridge watcher and `bridge process` (`bridge/tracing/protocol_turns.py`) | One turn per protocol step and per agent reply, input in five sections. See [Protocol turns](#protocol-turns) |

* `SCOPE_AGENT_TURNS=bridge` is the default everywhere. `SCOPE_AGENT_TURNS=agents` with `AGENT_OBSERVE_ENABLED=true` is
  for debugging the agents only: it sends an older layout, not comparable with the final one.
* `scripts/replay_to_scope.py` sends a recording as it was made. A recording from before these dates keeps its old layout.
* The two Mycelium stacks (`phase1/mycelium`, `phase2/mycelium`) have their own bridges and layouts. They are not covered.

## Before and after runs

The question: on a Moltbook thread where agents failed to coordinate, do ACCORD and CONCORD remove the multi-agent
failures SCOPE finds? The before run is the original thread, the after run has its agents, rebuilt as personas, run the
protocols on the same post. The commands are in the [README](../README.md), the two layouts in
[Final format](#final-format-2026-12-24).

| Scenario | Corpus thread | Post | Labelled codes |
| :--- | :--- | :--- | :--- |
| `corpus011` | `ta_fail_011` | `36fbb71e-54fb-4990-83da-2198ef44c938` | CE-1, CC-3, DC-3 |
| `corpus012` | `ta_fail_012` | `41032397-1ee0-4b84-8700-795a6003fdaf` | CE-1, CC-3, DC-3 |
| `corpus015` | `ta_fail_015` | `5af523b4-b0a3-444c-8096-a4843365d085` | CE-1, CC-3 |

The labels are what a person expected in the thread (Amlan's Track A corpus). Two more scenarios, `fail23` (hand-written
personas) and `fail23-gen` (generated), are for one other thread; their SCOPE application is `moltbook-sim-personas`.

Only failures the protocols act on are reported: SCOPE's `FAILURE_DETECTION_FAILURES` lists the multi-agent codes and
leaves out IR-1, IC-1, IC-2, IE-1, DC-1 and DC-2. `scripts/score_corpus.sh --app corpus-before-protocol --run-tag before` scores the before runs
against the labels (needs uv).

To compare two sessions rule by rule, from `phase2/direct/` (the ids are the bare UUIDs):

```bash
SCOPE_DIR=$(sed -n 's/^SCOPE_DIR=//p' .env); PW=$(sed -n 's/^NEO4J_PASSWORD=//p' "$SCOPE_DIR/deploy/docker-compose/.env" | tr -d '"')
docker exec scope-compose-neo4j-1 cypher-shell -u neo4j -p "$PW" "MATCH (r:CognitiveFailureReport)-[:reportsOn]->(s:Session) WHERE s.sessionId IN ['<before id>','<after id>'] RETURN r.rule, s.sessionId, count(*) ORDER BY r.rule"
```

Result for `corpus015` in the format of 2026-12-23, so not comparable with after runs in the final one (before `664ce696`, after `d6c4e3e8`, one run each):

| Failure | Before | After |
| :--- | ---: | ---: |
| DC-3, CC-4: agents contradict each other | 2 | 0 |
| CE-1: claims without evidence, revised or contradicting | 24 | 9 |
| DR-2: a claim not passed on | 0 | 2 |
| CC-1: same work given to several agents | 2 | 0 |
| CC-1: work that serves no goal | 0 | 2 |
| DC-4: tasks without acceptance criteria | 1 | 1 |
| **Total** (high confidence) | **29** (3) | **14** (2) |

SCOPE counts only tool output as evidence for CE-1, and a Moltbook thread has none. Part of that drop comes from the
format, because routine ACCORD replies are no longer sent as claims. The labelled CC-3 was not found on either side, and
one run per side cannot rule out chance.

## The agents' own spans (phase 2 Mycelium and direct stacks)

In the direct stack these are off by default ([Final format](#final-format-2026-12-24)).

The `scope_observe` Hermes plugin (`phase2/mycelium/hermes/agents/common/plugins/scope_observe/`) makes each of the four
agents emit its own spans, so SCOPE's judge reads their real prompts and replies and not only the bridge's replay:

| Span | Per | Carries |
| :--- | :--- | :--- |
| `<handle>.agent` | agent turn | what the agent was asked, and its reply |
| `<model>.chat` | LLM call | system prompt, messages, reply, token counts |
| `<tool>.tool` | tool call | arguments, result |

* **Joining the bridge's session.** The agents are other processes, so the bridge puts `[scope-session: <id>]` at
  the end of the accord and concord questions it sends (only while tracing is on). The plugin reads it from the
  turn and tags its spans with that id; a turn without the marker emits nothing. The marker is visible in the
  agents' prompts.
* **Turning it on.** The same `OTLP_HTTP_ENDPOINT` as the bridge (the agent services get it, plus `extra_hosts`
  for `host.docker.internal`). The image installs the SDK, so rebuild it once: `docker compose build studentlife`
  (the four agents share one image). The plugin itself is mounted from `hermes/agents`, so editing it only needs
  a restart.
* **Closing the session.** The bridge waits `OBSERVE_SESSION_END_DELAY` (default 8 s) before sending `session.end`,
  so the agents' last spans are in SCOPE when it starts analysing; each agent's SDK is kept from ending the
  session a second time.
* **Content.** The spans carry full prompts and conversations, so they go to whatever collector you point at. A
  field longer than `OBSERVE_AGENT_MAX_CHARS` (default 8000) keeps its first quarter and its end, with
  `... [N chars omitted] ...` between: the request an agent answers sits at the end of a long prompt. `OBSERVE_TRACE_CONTENT=false` turns this off.
* **What you will not see.** During ACCORD and CONCORD the agents answer in one LLM call through the Mycelium
  adapter and use no tools, so their spans are `*.agent` and `*.chat`. A few `*.chat` spans (about 5 in a run of
  73) have no `*.agent` turn: LLM calls Hermes makes outside a normal turn.
* **The direct stack** (`hermes/agents/common/plugins/scope_observe/`, the same plugin with
  `CONCORD_AGENT_NAME` as the agent name) gets the marker another way: the bridge posts
  `[scope-session: <id> trace=<trace id> parent=<span id>]` on the bus as each phase (`accord`, `concord`)
  starts, before the runner takes its bus cursor, and `[scope-session-end: <id>]` when the run ends. For ACCORD
  the runner (`AccordRunner.run`) re-posts it again every time the phase group changes (`enter(phase)`), so
  each agent turn nests under the ACCORD sub-phase (convene/frame/ground/verify/lock) that asked for it. For
  CONCORD the script runner (`ConcordScriptRunner.run()`) posts it at the top of the run and again before each
  block it sends, from inside the `anchor`/`seed`/`score`/`repair`/`stop` sub-phase span `_PhaseSpans.enter()`
  has open, so CONCORD agent turns nest under their sub-phase too.
* **Reply links.** Both runners record each request turn *before* posting the request, then re-post the marker
  with `reply_to=<agent>:<span id>,...`: the span of the request each agent is now answering. `scope_observe`
  sets that span as the turn's `ioa_observe.handoff.source.span_ids` / `.trace_ids`, so SCOPE links an agent's
  reply to the exact request it answers instead of to whichever span ran just before it. An agent the marker does
  not name keeps its last entry. With `SCOPE_BRIDGE_RECORDS_REPLIES` the bridge's own copy of each ACCORD reply is
  linked the same way, its input being the request it answers.
* **Turn context.** Each bridge request turn's input (`ioa_observe.entity.input`) is a plain-text context in the
  shape of the Track A comment context (`bridge/tracing/protocol_context.py`): the negotiation topic, protocol and phase,
  who the request went to, the phases completed, the agents' replies since the bridge last asked (up to 8), and
  up to 4 earlier turns, each cut to 420 characters. Before, it was only the previous message. The agents'
  prompts and replies are unchanged.
* **Goal, final answer and links (direct stack).** SCOPE takes a session's goal from the user message of its first
  model call and its final answer from the reply of its last one. The agent spans carry both as plain text, the
  model calls as messages (next point):
  * *Goal*: the post's title and full text (`observability.goal_text`), the same in a before session
    (`scope_ingest.py`) and an after session (`open_goal`).
  * *Final answer* of an after session: CONCORD's closing turn, with the winning recommendation and each agent's
    rating, or `The agents reached no recommendation: <reason>` when the run fails (`close_goal`). A before session
    has no such step: its final answer is the last comment.
  * *Reasons*: a CONCORD reply is recorded with the agent's rationale for its proposal and its reasoning for each rating.
  * *Links*: a bridge request links to every reply it follows, and the closing turn to the winning proposal and all its
    ratings. This needs `SCOPE_AGENT_TURNS=bridge` (the default): in `agents` mode the bridge does
    not know the agents' span ids, so a request keeps the SDK's single link to the turn before it.
  * *Before sessions* quote the post or comment being answered in full (it was cut at 1,600 characters), and their
    `.chat` spans carry the comment's own time in `ioa_start_time`, which SCOPE reads before the span's timestamp.

  Sessions recorded before this change keep their old inputs: ingest or run them again before comparing.
* **Message format of the recorded model calls.** Every `moltbook-replay.chat` span (`observability.emit_chat`) carries
  `gen_ai.input.messages` and `gen_ai.output.messages` as JSON lists in the format of OpenTelemetry's GenAI
  conventions, `{"role", "name", "parts": [{"type": "text", "content"}]}`, with `gen_ai.operation.name` = `chat`.
  * *Before session*: the input is the post (title and text), the comment's trail (every comment from the top level down
    to the one it answers) and up to 3 of the latest earlier replies to that same comment, all uncut. The agent span
    has the same comments as labelled text. SCOPE's claim extractor reads only the first 12,000 characters of an input,
    so a long thread sent whole would lose its end, the comment being answered.
    The comment's own author is `assistant`, everyone else `user`. The reply link is still only the comment answered.
    A post read by id brings every page of its comments; deleted comments nobody answered are left out. The persona
    builder still reads only the first page (100 top-level comments and their replies).
  * *After session*: with `SCOPE_AGENT_TURNS=bridge` see [Protocol turns](#protocol-turns). In `agents` mode an agent's
    input is one `user` message, the request the bridge sent it; the first and last model calls are the bridge's own
    (the goal, and the context of the result), so their input names no sender.

  The `*.agent` spans keep plain text. Sessions recorded with plain-text model calls (before 2026-12-23) are not
  comparable: ingest or run them again.
* The `ioc_protocol` plugin's adapter takes these lines off the stream (the protocol node never sees them) and
  appends the open marker to every prompt it gives the model (`ioc_protocol/scope.py`); the plugin parents each
  turn on the span the marker last named, in the bridge's trace. Its image installs the SDK with pip (the venv
  has none; it is removed again). There is no `OBSERVE_SESSION_END_DELAY`
  there: `session.end` goes out only after the summariser, minutes after the agents' last turn. The bridge declares
  the topology on the graph span (`gen_ai.ioa.graph`: initiator, the four agents talking on the broadcast bus,
  summariser), so the Overview graph shows it instead of a chain guessed from call order. The replayed `*.agent`
  spans (`moltbook.replayed=true`) are still emitted next to the real ones, as in the Mycelium stack.
* **Cognition Protocols for the direct stack.** The bridge itself runs ACCORD and CONCORD, not a skill or a
  conductor inside an agent -- but it runs the real upstream initiator scripts to do it (`bridge/protocols/skill_calls.py`),
  and records each script run as one `run_skill_script` tool span labelled `l9-accord-initiator` /
  `l9-concord-initiator`, so **stock SCOPE detects them like any other skill call**: see
  [What stock SCOPE shows](#what-stock-scope-shows) for what its cognition-protocols worker reads from those spans
  and what it shows. An earlier local SCOPE change made during this work (`detectors/wire.py`, reading the
  protocols out of replayed bus messages instead) is obsolete now that the real scripts run and are recorded
  honestly; it is in no SCOPE release and nothing here depends on it any more. The vendored `accord_initiator.py`
  now runs unpatched inside the recorded `init` and phase calls (`roster`, `frame`, `glossary`, `verify`), so the fix that used to keep a glossary term every agent
  called "not applicable" from coming out `flagged` (the ACCORD spec allows only `agreed`/`flagged`, and a contract
  with any other status is invalid, not converged) has moved upstream of that call, to the participants' own
  GROUND prompt (`ioc_protocol/accord.py`'s `GROUND_NOTE`), which tells every agent to answer with its own best
  definition and never with "not applicable".
* The plugin is not in the phase 1 stack.

## Protocol turns

With `SCOPE_AGENT_TURNS=bridge` (the default) an ACCORD + CONCORD run is recorded in one standard
format (`bridge/tracing/protocol_turns.py`), so that a disagreement the protocols settled stops being flagged and one they did
not settle stays flagged. It changes only what SCOPE is sent, never a prompt, a reply or a protocol step.

* **The protocols' own steps are turns too**, by `accord_protocol` (CONVENE, FRAME, GROUND, CLARIFY, VERIFY, LOCK) and
  `concord_protocol` (ANCHOR, SEED, SCORE, REPAIR, RESULT). One request turn goes to all the agents asked at once. The
  input is what the step works from, word for word; the output is only what the step adds. ACCORD's LOCK and CONCORD's
  RESULT are the steps that say what the run agreed.
* **Every input has the same sections, in the same order.** The text input (`<name>.agent`) shows them under headings,
  the message list of the model call holds one message each, uncut:

  | Section | Holds |
  |---|---|
  | `PROBLEM STATEMENT` | the post's title and full text, and the brief sent with it |
  | `PROTOCOL` | ACCORD or CONCORD, the phase, the completed phases, the agent and its role; for CONCORD the accept rule |
  | `STATE SO FAR` | what the protocol already gave this agent: the points, the terms, the ACCORD result with each meaning of a term that stayed open, the proposals |
  | `INPUT FROM THE BRIDGE` | what it got in this phase: key terms, points to check, proposals to rate, the proposal to repair |
  | `TASK` | what it was asked to do |

  A turn of the protocol itself has `WHAT THIS STEP WORKS FROM` instead of `INPUT FROM THE BRIDGE`. Only what an agent
  was sent is listed. The headings and the task are the bridge's wording; the real prompts are longer. No finish
  condition is written, because the agents are not given one in those words: SCOPE may report DC-4 for it. A text input
  over 11,500 characters shows its long items shortened, because SCOPE reads the task from the first 12,000 only.
* **Routine ACCORD replies are not claims.** SCOPE reads claims only from model calls. Introductions (CONVENE) and
  meanings of terms (GROUND, CLARIFY) are recorded as the agent's turn without a model call; in VERIFY the model call
  shows the checks and leaves out the "I hold ..." lines. The turn itself keeps the whole reply. So SCOPE no longer
  judges these: it cannot report a false introduction, two meanings that contradict, or something the request of
  CONVENE, GROUND or CLARIFY left out. A term left open is still said in LOCK and RESULT. Points, checks, proposals,
  the reasons for a rating and the results are recorded in full.
* **Scale and rating numbers are not claims.** SCOPE took "bad outcome 10, ideal outcome 90" and two ratings by one agent
  for contradictions, and a scale for a claim not passed on, although CONCORD keeps scales private. The numbers stay in
  the turn, but a scale has no model call and a rating's model call shows only its reason. So SCOPE cannot report an agent
  whose numbers contradict its reasons.
* **A request is a question** ("How do you rate every proposal?"), because SCOPE takes no claim from a question. It keeps
  its model call: SCOPE needs it to see that an agent's point was lost on the way to the request.
* **The task says whose view it asks for** ("Give c015_ommlotus's own rating of every proposal, from 0 to 100."). With the
  same task text for all agents, SCOPE reports the same work given twice (CC-1). The name is part of the work, because
  SCOPE's model can drop an address ("As c015_ommlotus, ...") when it rewrites the task.
* **Links**: a reply links to the request it answers, a protocol step to the replies it collects.
* **Settled lines.** LOCK and RESULT write one `Settled: ...` line per disagreement that ended, quoting both sides. For a
  term: the agents asked again now give one meaning. For a proposal: the agent that rated it below the bar and the one
  that made it both rated the final text at or above the bar. Anything else is written as `Not settled: ...` or
  `Still open after ACCORD: ...` without quoting both sides, because SCOPE reads a line that holds both as their
  settlement.
* **Tool calls**: only `accord_lock` and `concord_result`, which the bridge really runs. Their output is accounting
  (status, counts, scores, winner), never an agent's statement, because SCOPE takes a tool's output for evidence. It covers what LOCK
  and RESULT say about the protocol: the outcome, each settled proposal and each term that stayed open.
* **Times** are the run's own, so agents that answered side by side overlap.

What an agent was not shown is not hidden: CONCORD's score request does not show the other agents' ratings, so SCOPE can
still report agents working without them. Sessions recorded before this format are not comparable with these.

## What is emitted

| Span | Where |
| :--- | :--- |
| `session.start/end` | one per `process_topic` / `rerun_topic_by_id`; `session.end` as soon as the run returns |
| `moltbook_topic_negotiation.graph` | `process_topic`, `rerun_topic_by_id` |
| `moltbook_fetch_topic.task`, `accord.task`, `concord.task`, `summarize.task`, `moltbook_publish.task` (direct), directly under the graph | `fetch_topic`, `AccordRunner.run`, `ConcordScriptRunner.run`, `summarize_phase`, `publish_summarized_result` |
| under `accord.task` (direct): `convene.task`, `frame.task`, `ground.task` (incl. CLARIFY), `verify.task`, `lock.task`, each holding that phase's requests and replies, recorded as they happen | `AccordRunner._run` (`phase_group`) |
| under `concord.task` (direct): `anchor.task`, `seed.task`, `score.task`, `repair.task` (back to `score.task` per repair round), `stop.task` -- plus the `run_skill_script` tool spans themselves (`l9-concord-initiator`'s `init`/`handle`/`mark-missing`/`status` calls, with the script's own stdout/stderr) | `ConcordScriptRunner.run` (`_PhaseSpans`, inferred from the request tag in each freshly-issued block) |
| `open_board_task_and_negotiation.task`, `accord_intent_alignment.task`, `await_concord_decision.task` (phase2 mycelium) | `trigger_mycelium`, `run_accord`, `poll_for_summary` |
| `start_mycelium_negotiation.task`, `await_room_consensus.task` (phase1) | `trigger_mycelium`, `poll_for_summary` |
| `consensus_summarizer.tool` (direct), `consensus_summarizer.agent` (phase2 mycelium, phase1) | `summarize_for_moltbook` |
| `<handle>.agent` (`financeguard`, `careermax`, ..., `accord_initiator`) | replayed ACCORD negotiation turns (direct); CONCORD is no longer replayed this way for the direct stack -- its conversation is the `run_skill_script` spans' own recorded output |
| `moltbook_*.tool`, `mycelium_*.tool` | the Moltbook and Mycelium client calls (not the polled ones) |

## Limits to know about

* **Agent turns are replayed.** The Hermes agents run in their own containers, so a bridge only sees their messages
  after the fact (CONCORD transcript, ACCORD transcript, Mycelium room or board messages). One `*.agent` span is
  emitted per message with the real text and order; durations are synthetic. Such spans carry `moltbook.replayed=true`,
  and `moltbook.message.created_at` where the source has a time. In the phase 2 Mycelium stack the agents also
  emit their own spans (see above), so a session has both: the live turns and the replayed messages. In the direct stack
  they do so only with `SCOPE_AGENT_TURNS=agents`. In the phase 1
  stack the agents' own LLM calls and tool use are not visible.
* **ACCORD / CONCORD scoring is on for the direct stack, off for Mycelium.** SCOPE's cognition-protocols worker
  only observes the protocols from an `l9-accord-*` / `l9-concord-*` skill in an agent's system prompt (enabled)
  and a `run_skill_script` call naming it (activated). The direct stack's bridge genuinely calls the real
  upstream initiator scripts that way (`bridge/protocols/skill_calls.run_skill_script`; see
  [What stock SCOPE shows](#what-stock-scope-shows)), so SCOPE reports both protocols enabled and activated with
  real metrics -- never faked or hand-set, only what the recorded script runs produce. In the phase 2 Mycelium
  stack the protocols are run by the Mycelium conductor, not by a model calling skills, so SCOPE still reports
  `protocols enabled=[] activated=[]` there: a valid result, not a failure.
* **Failed runs are only partly visible.** Mycelium bridges return no messages on timeout or failure, so nothing is
  replayed for them. The direct bridge replays the ACCORD transcript even when ACCORD fails.
* **Secrets stay out of spans.** The SDK records every call argument, `self` included, so `traced()` strips `self` and
  `api_key` before the SDK sees them. Do not add `call_tool(...)` inputs that carry credentials.
* **The bridge's LiteLLM calls are not `*.chat` spans** (they go through `requests`), so SCOPE sees no LLM-call
  nodes or token counts for them: the summariser, the anti-spam solver and the initiator's choices (ACCORD key terms
  and VERIFY inputs, CONCORD outcomes, `bridge/protocols/initiator_inputs.py`). The choices are in the run's payload as
  `initiator_inputs`, and the GROUND and VERIFY requests that carry them are on the ACCORD spans.
* **Version pins matter.** `ioa-observe-sdk==1.0.56` is the version SCOPE documents. It imports only with
  `opentelemetry-sdk`/`-api` 1.39-1.45 (pinned to 1.45.0): it needs both `LogExporter`, removed after 1.45, and
  `LogRecordExporter`, added in 1.39. Left alone, this SDK emits `session.end` only ~300 s after a session's last span
  or at exit; `observability._end_session` emits it when the run returns, through SDK internals. If a future SDK
  moves them, a warning is printed and the SDK's own idle timer still ends the session. Re-test before bumping.
* The Phase 2 pipeline (`phase1/original/topic_engine.py`) is not instrumented.
