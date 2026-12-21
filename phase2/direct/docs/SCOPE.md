# SCOPE tracing

How the direct stack (and the other two bridges) send traces to [SCOPE](https://ioc-project.github.io/scope/), and
what SCOPE shows for them. Paths are from the repository root unless they start with `bridge/`, `scripts/` or
`hermes/`, which are in `phase2/direct/`. Setting SCOPE up is in [`RUNBOOK.md`](RUNBOOK.md), section 3.

The three bridges (`phase1/mycelium/bridge`, `phase2/mycelium/bridge`,
`phase2/direct/bridge`) can emit [AGNTCY Observe SDK](https://github.com/agntcy/observe) spans, which is
the only input [SCOPE](https://ioc-project.github.io/scope/) turns into a knowledge graph (it silently skips any other
span). SCOPE then reports cognitive failures per negotiation (e.g. DC-3 no binding proposal, CC-3 conflicting outputs
committed, CE-1 no verification, DR-2 information lost at a handoff).

Each bridge folder carries its own copy of `observability.py` (each is a separate image, so a shared file is not
reachable from the build context). Keep the three copies identical.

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
subprocesses (`bridge/skill_calls.run_skill_script`) and records each run as one `run_skill_script` tool span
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

## The agents' own spans (phase 2 Mycelium and direct stacks)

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
  the runner (`accord_runner._run`) re-posts it again every time the phase group changes (`enter(phase)`), so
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
  shape of the Track A comment context (`bridge/protocol_context.py`): the negotiation topic, protocol and phase,
  who the request went to, the phases completed, the agents' replies since the bridge last asked (up to 8), and
  up to 4 earlier turns, each cut to 420 characters. Before, it was only the previous message. The agents'
  prompts and replies are unchanged.
* The `ioc_protocol` plugin's adapter takes these lines off the stream (the protocol node never sees them) and
  appends the open marker to every prompt it gives the model (`ioc_protocol/scope.py`); the plugin parents each
  turn on the span the marker last named, in the bridge's trace. Its image installs the SDK with pip (the venv
  has none; it is removed again). There is no `OBSERVE_SESSION_END_DELAY`
  there: `session.end` goes out only after the summariser, minutes after the agents' last turn. The bridge declares
  the topology on the graph span (`gen_ai.ioa.graph`: initiator, the four agents talking on the broadcast bus,
  summariser), so the Overview graph shows it instead of a chain guessed from call order. The replayed `*.agent`
  spans (`moltbook.replayed=true`) are still emitted next to the real ones, as in the Mycelium stack.
* **Cognition Protocols for the direct stack.** The bridge itself runs ACCORD and CONCORD, not a skill or a
  conductor inside an agent -- but it runs the real upstream initiator scripts to do it (`bridge/skill_calls.py`),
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
  and `moltbook.message.created_at` where the source has a time. In the phase 2 Mycelium and direct stacks the agents also
  emit their own spans (see above), so a session has both: the live turns and the replayed messages. In the phase 1
  stack the agents' own LLM calls and tool use are not visible.
* **ACCORD / CONCORD scoring is on for the direct stack, off for Mycelium.** SCOPE's cognition-protocols worker
  only observes the protocols from an `l9-accord-*` / `l9-concord-*` skill in an agent's system prompt (enabled)
  and a `run_skill_script` call naming it (activated). The direct stack's bridge genuinely calls the real
  upstream initiator scripts that way (`bridge/skill_calls.run_skill_script`; see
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
  and VERIFY inputs, CONCORD outcomes, `bridge/initiator_inputs.py`). The choices are in the run's payload as
  `initiator_inputs`, and the GROUND and VERIFY requests that carry them are on the ACCORD spans.
* **Version pins matter.** `ioa-observe-sdk==1.0.56` is the version SCOPE documents. It imports only with
  `opentelemetry-sdk`/`-api` 1.39-1.45 (pinned to 1.45.0): it needs both `LogExporter`, removed after 1.45, and
  `LogRecordExporter`, added in 1.39. Left alone, this SDK emits `session.end` only ~300 s after a session's last span
  or at exit; `observability._end_session` emits it when the run returns, through SDK internals. If a future SDK
  moves them, a warning is printed and the SDK's own idle timer still ends the session. Re-test before bumping.
* The Phase 2 pipeline (`topic_engine.py` at the repo root) is not instrumented.
