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

**One command (direct stack).** Set two lines in `direct/.env` and start everything from the POC:

```bash
SCOPE_DIR=../../../scope                          # your SCOPE checkout (holds deploy/docker-compose)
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
you pull or edit it. The SCOPE checkout must be one with the cost fix and the ACCORD/CONCORD wire detector (stock SCOPE
costs DeepSeek models like gpt-4o and finds no protocols in these sessions). The manual steps:

1. Start SCOPE ([Deploy SCOPE](https://ioc-project.github.io/scope/tutorials/deploy-scope/)):

   ```bash
   git clone https://github.com/ioc-project/scope.git
   cd scope/deploy/docker-compose
   cp .env.template .env   # replace the change-me passwords; set LLM_MODEL_NAME, EMBEDDING_MODEL_NAME,
                           # LLM_GATEWAY_BASE_URL and LLM_GATEWAY_API_KEY (the analysis workers' LLM)
   docker compose up -d --build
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
  code does. SCOPE's cognition-protocols worker finds them from their messages (`detectors/wire.py` in SCOPE):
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
  Glossary terms every agent called not applicable get status `not_applicable` from `accord_runner.patch_not_applicable`:
  the ACCORD spec allows only `agreed`/`flagged`, so SCOPE marks such a contract invalid.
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
