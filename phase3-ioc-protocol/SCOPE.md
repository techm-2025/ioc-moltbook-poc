# SCOPE tracing for the bridges

The three bridges (`phase1/mycelium/bridge`, `phase3-ioc-protocol/mycelium/bridge`,
`phase3-ioc-protocol/direct/bridge`) can emit [AGNTCY Observe SDK](https://github.com/agntcy/observe) spans, which is
the only input [SCOPE](https://ioc-project.github.io/scope/) turns into a knowledge graph (it silently skips any other
span). SCOPE then reports cognitive failures per negotiation (e.g. DC-3 no binding proposal, CC-3 conflicting outputs
committed, CE-1 no verification, DR-2 information lost at a handoff).

Each bridge folder carries its own copy of `observability.py` (each is a separate image, so a shared file is not
reachable from the build context). Keep the three copies identical.

## Running it

SCOPE is not part of these stacks. It ships its own Docker Compose stack (OTel collector, ClickHouse, RabbitMQ, Neo4j,
the analysis workers, API and dashboard; Docker needs about 6 GB of memory), and the bridges only send spans to its
collector. Nothing SCOPE-specific runs in the bridge besides the SDK.

These stacks use **stock SCOPE**: a plain clone of `ioc-project/scope` running its released images, with no
changes. What that gives and what it does not is in [What stock SCOPE shows](#what-stock-scope-shows) below.

**One command (direct stack).** Clone SCOPE next to this repository and fill in its `.env` once (step 1 below), then
set two lines in `direct/.env` and start everything from the POC:

```bash
SCOPE_DIR=../../../scope                          # the SCOPE clone (holds deploy/docker-compose)
OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318
```

```bash
cd direct
scripts/up.sh --no-watch        # SCOPE first (its own project, .env and volumes), then bus + agents + stack-health
docker compose run --rm --no-deps bridge process <post_id> --no-publish
scripts/down.sh                 # stops both; data is kept (never `down -v`)
```

`up.sh` waits until SCOPE's collector and API answer before starting the agents, and stops early if SCOPE's shell
scripts have Windows (CRLF) line endings, which break its containers. `--no-watch` leaves the bridge watcher off
(it posts publicly on Moltbook); without it the watcher starts as before. `--build-scope` rebuilds SCOPE's images after
you pull or edit it; without it, SCOPE runs its released images (pulled on first start). It also hides SCOPE's
Cognition Protocols tab (`SCOPE_COGNITION_PROTOCOLS_TAB=false`, passed as SCOPE's own `FF_COGNITION_PROTOCOLS`), which
stock SCOPE would always leave empty for these runs. The manual steps:

1. Start SCOPE ([Deploy SCOPE](https://ioc-project.github.io/scope/tutorials/deploy-scope/)):

   ```bash
   git clone https://github.com/ioc-project/scope.git
   cd scope/deploy/docker-compose
   cp .env.template .env   # replace the change-me passwords; set LLM_MODEL_NAME, EMBEDDING_MODEL_NAME,
                           # LLM_GATEWAY_BASE_URL and LLM_GATEWAY_API_KEY (the analysis workers' LLM)
   FF_COGNITION_PROTOCOLS=false docker compose up -d     # released images; the flag hides the empty protocols tab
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

Off by default: with no endpoint set, every decorator is a pass-through and the bridges behave exactly as before.
`OBSERVE_ENABLED=true|false` forces it either way; `OBSERVE_APP_NAME` names the application;
`OBSERVE_TRACE_CONTENT=false` drops span inputs and outputs (SCOPE then has nothing to analyse).

## What stock SCOPE shows

Checked on SCOPE 1.2.0 (workers), UI 1.1.0 and the API from `main` (2026-12-09), with a recorded direct-stack run
replayed into it (`scripts/replay_to_scope.py`):

| Session view | Stock SCOPE |
| :--- | :--- |
| Span tree: graph, `moltbook_fetch_topic`, `accord` (convene, frame, ground, verify, lock), `concord` (initialize, propose_score, select, repair, stop), `summarize`, the agents' own calls | correct |
| Token usage, duration, conversation, groundedness, answer relevancy, cognitive failures, latent space, health score | correct |
| **Cost** | **wrong, do not use it.** SCOPE merges a session's LLM calls into one, so it counts the tokens of 1 call out of ~40, and prices them at a fixed GPT-4 rate ($10 / $30 per million). Use Token Usage instead. |
| **Cognition Protocols** (ACCORD and CONCORD metrics) | **none, tab hidden.** SCOPE recognises the protocols only from calls to skills named `l9-accord-*` / `l9-concord-*`. No published version of the skills has that name (they are `accord-initiator`, `concord-initiator`, ...), and here the bridge runs the protocols itself, so nothing matches. The bridge's own logs and run records hold the ACCORD contract and the CONCORD scores and outcome. |
| Tool utilization accuracy | "—": SCOPE reads tool calls only under an agent span, and the bridge's tool spans sit under its phase tasks |

Nothing on the POC side changes this honestly: the cost is computed inside SCOPE, and making SCOPE count ACCORD would
mean recording skill calls that never happen. Both need changes in SCOPE itself.

## The agents' own spans (phase 3 Mycelium and direct stacks)

The `scope_observe` Hermes plugin (`mycelium/hermes/agents/common/plugins/scope_observe/`) makes each of the four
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
* **The direct stack** (`direct/hermes/agents/common/plugins/scope_observe/`, the same plugin with
  `CONCORD_AGENT_NAME` as the agent name) gets the marker another way: the bridge posts
  `[scope-session: <id> trace=<trace id> parent=<span id>]` on the bus as each phase (`accord`,
  `concord`) starts, and again as each ACCORD and CONCORD sub-phase opens (so each agent turn sits under the sub-phase that asked for it), before the runner takes its bus cursor, and `[scope-session-end: <id>]` when the run
  ends. The `concord_room` adapter takes these lines off the stream (the protocol node never sees them) and appends
  the open marker to every prompt it gives the model (`concord_room/scope.py`); the plugin parents each turn on the
  span the marker names, so the agents' turns sit under the phase that asked for them, in the bridge's trace. Its
  image installs the SDK with pip (the venv has none; it is removed again). There is no `OBSERVE_SESSION_END_DELAY`
  there: `session.end` goes out only after the summariser, minutes after the agents' last turn. The bridge declares
  the topology on the graph span (`gen_ai.ioa.graph`: initiator, the four agents talking on the broadcast bus,
  summariser), so the Overview graph shows it instead of a chain guessed from call order. The replayed `*.agent`
  spans (`moltbook.replayed=true`) are still emitted next to the real ones, as in the Mycelium stack.
* **Cognition Protocols for the direct stack.** No skill and no conductor runs the protocols there: the bridge's own
  code does, so **stock SCOPE does not detect them** (see [What stock SCOPE shows](#what-stock-scope-shows)). What
  follows is what the bridge records for a SCOPE that reads the protocols from their messages, as a local SCOPE change
  did during this work (`detectors/wire.py`, in no SCOPE release). Its cognition-protocols worker found them:
  CONCORD from its `<concord-*>` elements, ACCORD from replies whose delivery line (`state` and `check`) echoes a
  request of the session. The evidence is `wire:accord/<phase>` and `wire:concord/<kind>`.
  The ACCORD metrics (in `ioc-project/cognition-protocols`, `accord_mce_metrics/wire.py`) read the same messages for
  activation and phase coverage, and the contract from the initiator's last replayed turn: when the kernel locks, the
  runner adds the kernel's own result to the transcript and the replay records it as `accord_initiator`'s output. The lock
  record also carries `timing` (the run's real start and lock times), since replayed spans carry the time of the
  replay; the ACCORD cost window is read from it. The specialists' definitions for the correctness metrics come from
  their GROUND / CLARIFY replies. For CONCORD the bridge builds a run record from the bus messages it read (anchors,
  candidates, scores with reasoning, outcome, winner, phase marks; thresholds as fractions) and replays it as
  `{"concord_run": ...}`, the initiator's last turn; the CONCORD metrics (`session.from_record`) read the run from it.
  A glossary term every agent called not applicable is `agreed` with `unused: true` (`accord_runner.patch_not_applicable`),
  not a status of its own: the ACCORD spec allows only `agreed`/`flagged`, and SCOPE marks a contract with any other
  status invalid (not converged).
* The plugin is not in the phase 1 stack.

## What is emitted

| Span | Where |
| :--- | :--- |
| `session.start/end` | one per `process_topic` / `rerun_topic_by_id`; `session.end` as soon as the run returns |
| `moltbook_topic_negotiation.graph` | `process_topic`, `rerun_topic_by_id` |
| `moltbook_fetch_topic.task`, `accord.task`, `concord.task`, `summarize.task`, `moltbook_publish.task` (direct), directly under the graph | `fetch_topic`, `AccordRunner.run`, `ConcordRunner.run`, `summarize_phase`, `publish_summarized_result` |
| under `accord.task` (direct): `convene.task`, `frame.task`, `ground.task` (incl. CLARIFY), `verify.task`, `lock.task`, each holding that phase's requests and replies, recorded as they happen | `AccordRunner._run` (`phase_group`) |
| under `concord.task` (direct): `initialize.task`, `propose_score.task`, `select.task` (an instant; input = the engine's decision), `repair.task`, back to `propose_score.task` per repair round, `stop.task` (the run record) | `ConcordRunner._run` (`_Phases`, a shadow engine fed from the bus) |
| `open_board_task_and_negotiation.task`, `accord_intent_alignment.task`, `await_concord_decision.task` (phase3 mycelium) | `trigger_mycelium`, `run_accord`, `poll_for_summary` |
| `start_mycelium_negotiation.task`, `await_room_consensus.task` (phase1) | `trigger_mycelium`, `poll_for_summary` |
| `consensus_summarizer.tool` (direct), `consensus_summarizer.agent` (phase3 mycelium, phase1) | `summarize_for_moltbook` |
| `<handle>.agent` (`financeguard`, `careermax`, ..., `accord_initiator`) | replayed negotiation turns |
| `moltbook_*.tool`, `mycelium_*.tool` | the Moltbook and Mycelium client calls (not the polled ones) |

## Limits to know about

* **Agent turns are replayed.** The Hermes agents run in their own containers, so a bridge only sees their messages
  after the fact (CONCORD transcript, ACCORD transcript, Mycelium room or board messages). One `*.agent` span is
  emitted per message with the real text and order; durations are synthetic. Such spans carry `moltbook.replayed=true`,
  and `moltbook.message.created_at` where the source has a time. In the phase 3 Mycelium stack the agents also emit
  their own spans (see above), so a session has both: the live turns and the replayed messages. In the phase 1 stack
  and the direct stack the agents' own LLM calls and tool use are not visible.
* **ACCORD / CONCORD scoring is off.** SCOPE's cognition-protocols worker only observes the protocols: it needs an
  `l9-accord-*` / `l9-concord-*` skill in an agent's system prompt (enabled) and an `activate_skill` or
  `run_skill_script` call naming it (activated). Here the protocols are run by the Mycelium conductor (phase 3
  Mycelium) or by Python in the `concord_room` plugin and the bridge (direct), not by the model calling skills, so
  SCOPE reports `protocols enabled=[] activated=[]`: a valid result, not a failure. Do not fake the skill calls.
* **Failed runs are only partly visible.** Mycelium bridges return no messages on timeout or failure, so nothing is
  replayed for them. The direct bridge replays the ACCORD transcript even when ACCORD fails.
* **Secrets stay out of spans.** The SDK records every call argument, `self` included, so `traced()` strips `self` and
  `api_key` before the SDK sees them. Do not add `call_tool(...)` inputs that carry credentials.
* **LiteLLM calls are not `*.chat` spans** (they go through `requests`), so SCOPE sees no LLM-call nodes or token
  counts; the summarizer's input and output are on its `*.agent` span.
* **Version pins matter.** `ioa-observe-sdk==1.0.56` is the version SCOPE documents. It imports only with
  `opentelemetry-sdk`/`-api` 1.39-1.45 (pinned to 1.45.0): it needs both `LogExporter`, removed after 1.45, and
  `LogRecordExporter`, added in 1.39. Left alone, this SDK emits `session.end` only ~300 s after a session's last span
  or at exit; `observability._end_session` emits it when the run returns, through SDK internals. If a future SDK
  moves them, a warning is printed and the SDK's own idle timer still ends the session. Re-test before bumping.
* The Phase 2 pipeline (`topic_engine.py` at the repo root) is not instrumented.
