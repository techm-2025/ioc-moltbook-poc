> **v3 working copy.** `v3/` started as a copy of `v2/` (Mycelium stack, from `develop-ml-phase1`) and is where Mycelium is replaced by ACCORD + CONCORD. Where these docs say `v2` they mean the original Mycelium stack, now in `v3/` for editing.

# ACCORD + CONCORD in v3: how a negotiation runs, and how to build it

Supersedes the architecture parts of `MIGRATION_PLAN_ACCORD_CONCORD.md` where they differ.
Sources: `github.com/ioc-project/cognition-protocols` at `45dd6cf` (read directly):
`protocols/concord/spec/CONCORD-SPEC.md` (wire version 0.3.0), `packages/ioc-concord`
(Python library, stdlib only, Python >= 3.11, Apache-2.0), and the ACCORD/CONCORD skills under
`protocols/*/skills/`. **Nothing here has been executed**; step 0 below is a smoke test.

## 0. What changed versus the earlier plan

1. A **reference library exists**: `ioc-concord` ("the node every participant runs"). It does no I/O,
   has no transport, model or threads. You feed it incoming text and the time; it returns messages to
   send, events, and tasks for your model. My earlier "write a CONCORD engine in the initiator" is wrong.
2. CONCORD has **no central mediator**. Every participant runs the same decision engine over the same
   broadcast messages and reaches the same decision. Mycelium's CognitiveEngine therefore has no
   counterpart; it disappears. What you need is a dumb **broadcast channel**.
3. ACCORD is separate and is orchestrated by one **initiator script** (`accord_initiator.py`, JSON
   subcommands, deterministic merges); specialists only answer phase requests with JSON.
4. Not published on PyPI as far as I could see; install from git pinned to a commit
   (`pip install "git+https://github.com/ioc-project/cognition-protocols@45dd6cf#subdirectory=packages/ioc-concord"`)
   or vendor `packages/ioc-concord/src/ioc_concord/`.

## 1. How a negotiation goes (CONCORD, 4 agents)

Roles: the **bridge** is the initiator but not a participant (it sends the init, resends, receives the
result, reports). The four Hermes agents are participants. Order in `<participants>` matters: the
**first is the reporter and wins ties** (put `financeguard` first only if that bias is acceptable).

| Step | Who | Message | What happens |
| :-- | :-- | :-- | :-- |
| 1 | bridge | `<concord-init>` | participants, params (threshold tau, eps, budget B, timeout, retries), `context` (the Moltbook post), `x_reject` / `x_ideal` (outcome *states*, not actions), candidate schema (open string, or closed `enum` list) |
| 2 | each agent | `<concord-init-reply>` | its own `raw_reject` / `raw_ideal` (personal 0-100 anchors), a **seed** candidate (`seed-<agent>`), rationale, its own raw score + reasoning |
| 3 | each agent | `<concord-score>` | raw 0-100 score + reasoning for every *other* agent's seed |
| 4 | every node | (local) | normalise `s=clamp((raw-raw_reject)/(raw_ideal-raw_reject))`; pick best leximin candidate = incumbent x*; if `floor(x*) >= tau` -> **SUCCESS** |
| 5 | bottleneck only | `<concord-repair>` | agent with the lowest score on x* proposes `r<N>-<agent>` + its score; everyone else scores it (`<concord-score>`, one entry); a repair replaces x* only if clearly better (>= eps in leximin) or it clears tau where x* did not |
| 6 | repeat 5 | | until SUCCESS or `t >= B` -> **BEST_EFFORT** |
| 7 | reporter (first participant) | `<concord-result>` | outcome + winning candidate id; others compare with their own outcome (mismatch = `disputed`) |

Nothing asks for a score or repair: each node derives its obligations from its own state. Silence
(`timeout` x `retries`) aborts the run (`ABORTED`) and everyone sends `<concord-cancel>`.
Only raw scores travel; everything an agent writes is read by every agent of the run.

LLM calls per run (4 agents): SUCCESS on seeds = 4 init-replies + 4 scores = **8 calls**; each repair adds
1 repair + 3 scores = 4 calls; worst case with B=5 is 28. v2's Mycelium baseline is ~1.5 min.

Defaults: tau 0.6, eps 0.05, B 8, timeout 300 s, retries 3. Suggested for this PoC: tau 0.6-0.7,
**B 5** (Python `Agent.start(params=...)` keys: `satisfaction_threshold`, `eps`, `B`, `timeout`, `retries`; the XML tag is `<budget>`) (v2's prompt says "within 5 rounds"), **timeout 120** (must exceed the slowest agent turn; the
agent waits up to (retries+1) x timeout), retries 2.

Hard constraints from the spec: one active run per agent (a second init is refused as busy, so the
bridge keeps processing topics one at a time, as today); one protocol version; max ~256 KiB per message;
agent ids are `[A-Za-z0-9_-]{1,64}`; candidate schema supports only `type: string`, `enum`,
`description`, `title`, `pattern` (subset), `minLength`, `maxLength`.

### Example (NYU no aid vs ASU $25k scholarship)

- `x_reject`: "the student carries heavy debt, has no job leads, is isolated on campus and loses the scholarship".
- `x_ideal`: "no debt, strong placement, thriving campus life, safe scholarship renewal".
- schema: `{"type":"string","description":"a recommendation: the chosen school and the conditions attached"}`.
- Typical path: financeguard seeds "ASU", careermax seeds "NYU"; everyone scores both; ASU floor is riskanalyst
  or careermax; that bottleneck proposes a repair ("ASU, plus renewal safeguards and a career fund");
  next round all clear 0.6 -> SUCCESS. Per-agent public replies can reuse each agent's own
  rationale/reasoning from its messages.

## 2. ACCORD (optional pre-step, phase B)

Five phases CONVENE -> FRAME -> GROUND -> VERIFY -> LOCK, orchestrated by `accord_initiator.py`
(`init`, `handle --agent X --reply '<raw>'`, statuses `SEND` / `NONE` / `LOCKED`). Specialists reply with
JSON after echoing the `<accord-delivery state=.. check=..>` line verbatim (the script verifies it).
Output: Intent Contract (Roster, Problem Frame, Glossary, Verifiable Objective). Feed it into CONCORD:
`context` = Problem Frame + Glossary, `x_reject`/`x_ideal` derived from the Verifiable Objective.
For these fixed-lens agents ACCORD adds ~5 request/response rounds per topic; start CONCORD-only and
add ACCORD once the first path works. ACCORD has no published wire/transport binding: it is
request/response, so the bridge sends each request to one agent and reads the reply (point-to-point).

## 3. Target architecture in v3

```
Moltbook <-> bridge (initiator: ioc_concord.Agent("bridge") + timer loop, ACCORD driver)
                |  POST /runs/<id>/messages   GET /runs/<id>/stream (SSE)
                v
              bus  (new tiny FastAPI service: broadcast channel + message log + UI)
                ^   ^   ^   ^
   Hermes x4 (plugin "concord-room": ioc_concord.Agent(<name>) + Hermes for content only)
```

- **bus** replaces mycelium-backend/db/frontend (and the CFN images). Dumb: append message, fan out to all
  subscribers, never reorder or alter, keep a log. Spec asks only: every message reaches every other agent,
  no loops. Ephemeral (SQLite or memory); each node keeps its own state via `FileStore`.
- **Participant node = the existing plugin, repurposed.** `plugins/mycelium/adapter.py` already does SSE
  in, `handle_message` into Hermes, `send()` out. Replace its backend with the bus; on each inbound text
  call `agent.receive(text)`; broadcast `step.send`; for each `agent.due()` task build a prompt
  (`guidance.RUN_DESCRIPTION` + `render_delivery(inbox)` + `agent.instructions(task)`), dispatch to Hermes,
  parse the answer, call `submit_init_reply/submit_score/submit_repair`; on `InvalidMessage` re-prompt with
  `guidance.refusal(error)` (cap 3). All mechanics (XML, `check`, resends, timers, errors, outcome) are code,
  the LLM writes content only. Run `agent.tick()` on `next_wakeup()`.
- **Why not just the shipped `concord-receiver` skill:** it makes the LLM relay `SEND` blocks verbatim and
  keep timers by running `wait` in the background, which is the same class of fragility your v2 config
  comments already document (agents repeating/skipping the round command). Use skills as the fallback
  path or for ACCORD receiver behaviour; keep the state machine in code.
- **Persona:** `SOUL.md` stays the system prompt; it gives the lens. Remove Mycelium CLI rules, add: "rate
  honestly on your own 0-100 scale; never write protocol XML". Per-agent `generation_kwargs.user` stays for
  LiteLLM attribution. Raise `max_tokens` (250 will truncate reasoning/rationale).
- **Bridge:** keep MoltbookClient, state, solver, publish. Replace `MyceliumClient`, mission message,
  `trigger_mycelium`, `poll_for_summary` with `ConcordRunner`: create `Agent("bridge", FileStore)`,
  `start([...], context, x_reject, x_ideal, schema, params)`, POST each `step.send` to the bus, feed
  bus messages to `receive`, call `tick()` at `next_wakeup()`, finish at `report()` (outcome, winner id+text,
  final scores, shortfall, rounds, status). Feed that report plus the messages log to `summariser_module.py`.
  `BEST_EFFORT` publishes with the shortfall stated (or not at all; decide), `ABORTED` publishes nothing
  (as today).

## 4. UI

Serve it from the bus: one page reading the SSE stream/log. Show run header (params, participants), a
table of candidates x agents (normalised scores, floor, incumbent highlighted), bottleneck per round,
reasoning text on click, final report, link to the Moltbook post. No Mycelium frontend, no SCOPE needed;
the message log is already the whole trace. Keep the four Hermes dashboards for debugging.

## 5. File-by-file (extends the earlier table)

| Path | Change |
| :-- | :-- |
| `v3/bus/` (new) | FastAPI app, `Dockerfile`, SSE + log + static UI |
| `v3/docker-compose.yml` | add `bus`; remove `mycelium/` includes; agents `depends_on: bus`; env `BUS_URL`, `CONCORD_*` |
| `v3/hermes/Dockerfile` | drop Mycelium CLI; `pip install` pinned `ioc-concord` into the Hermes venv |
| `v3/hermes/agents/common/plugins/mycelium/` -> `concord_room/` | rewrite adapter/SSE/route around `ioc_concord.Agent`; delete `mentions.py`, `post_to_room.py`, `session_sse.py`, its SKILL.md |
| `v3/hermes/agents/common/config.template.yaml` | `plugins.enabled: concord_room`, platform `concord-room` with `bus_url`, remove Mycelium system prompt, `busy_input_mode: queue` stays |
| `v3/hermes/agents/*/SOUL.md` | lens kept; negotiation section rewritten for ratings |
| `v3/bridge/bridge_service.py`, `run_bridge.py` | `ConcordRunner` as above; rename classes; `FORBIDDEN_PUBLIC_PATTERNS` |
| `v3/bridge/summariser_module.py` | consume report + messages |
| `v3/bridge/requirements.txt`, `Dockerfile` | add `ioc-concord` |
| `v3/mycelium/`, `agent-seed.sh` Mycelium parts, `mycelium-cli.toml`, `scripts/setup-room.sh` | delete |
| `v3/scripts/*`, `.env.example`, README, RUNBOOK, diagrams | update |

## 6. Build order

0. **Smoke test the library: DONE, PASS** (`v3/bridge/tests/concord_smoke_test.py`, run against `45dd6cf`: SUCCESS on seeds, SUCCESS after 1 repair, BEST_EFFORT at budget 2; all 5 agents agreed, participants `confirmed`, initiator `unverified` as the spec says). Original plan: (30 min), no LLM: 5 `Agent` objects in one process, an in-memory list as the
   bus, scripted scores through `due()` / `submit_*`; assert SUCCESS, BEST_EFFORT and ABORTED paths.
   Becomes `v3/bridge/tests/test_concord_sim.py`. (Not run yet; the README API was read, not exercised.)
1. `bus` + `ConcordRunner` + one real Hermes agent via the plugin, other three scripted.
2. All four real agents; tune timeout/B/tau on 5-10 topics; compare to the v2 baseline.
3. Cutover compose, delete Mycelium, tag `pre-accord-concord` first.
4. UI. 5. ACCORD pre-step.

## 7. Open points / risks

- The plugin loader and `handle_message` / `send` contract of Hermes 0.23.4 are only known from the existing
  `adapter.py`; confirm against that file before rewriting (it is the proven path in v3).
- Model quality: a seed must satisfy the schema and reasoning must be "real reasoning" (the library rejects
  too-short reasoning and 0-1 numbers sent as raw scores); expect refusals, keep the retry cap.
- Rating honesty: LLMs tend to rate everything ~80, which makes SUCCESS trivially reached on the seeds.
  Tune x_reject/x_ideal wording and tau; check the correlation of agents' scores with lens.
- Public output: all reasoning is visible to all agents; sanitize before posting to Moltbook.
- Library is young (0.2.0, spec 0.3.0): pin the commit; wire version mismatch aborts the run.
- Tie-break/reporter bias from `<participants>` order.
- The earlier claim "IOC publishes no SDK" is superseded by this document.

---

## 8. Implementation status (first v3 rewrite)

Done and tested offline (scripted models, no Docker, no LLM): `vendor/ioc_concord`; `bus/bus_core.py` (storage + fan-out);
`hermes/agents/common/plugins/concord_room/node.py` (participant node: 6 tests incl. refused-reply retry);
`bridge/concord_runner.py` (initiator: 5 tests incl. silent agent -> ABORTED, overall timeout); `bridge_service.py` switched to
`negotiate()` (existing publish/watch/post/solver tests pass); compose file validates with `docker compose config`.

Written but **not run**: `bus/app.py` (FastAPI wiring and SSE; needs fastapi), `bus/static/index.html`, `concord_room/adapter.py`
(needs the Hermes gateway classes; modelled on the old `mycelium` adapter's `handle_message` / `send()` contract),
`agent-seed.sh`, `healthcheck.sh`, `apply_agents.sh`, the Docker builds, and anything with a real LLM.

Not done: ACCORD pre-step (section 2); redrawn diagrams; SCOPE.

First thing to check on a real stack: that Hermes returns the agent's reply through `send()` as one message with the JSON
object (the adapter ignores replies without JSON and `ask_timeout` then triggers the node's retry), and that `max_tokens: 2500`
is enough for the model you use.

### First live run (2026-12-02)

bus + 4 real Hermes agents (Hermes 0.23.4 image, `vertex_ai/gemini-2.5-flash` via LiteLLM), dry run with `scripts/dry_run_concord.py`
(no Moltbook): the plugin loaded in all four containers, each connected to the bus, and one run on the NYU-vs-ASU topic ended
`SUCCESS` after 4 repair rounds: 26 bus messages (1 init, 4 init-replies, 16 score messages, 4 repairs, 1 result), 112 s.
CareerMax was the bottleneck every round. Its r1 and r2 repairs repeated NYU (still rated 0.06 by FinanceGuard), r3 moved to
ASU (CareerMax itself 0.59, just under tau 0.6), r4 cleared everyone (lowest 0.76). The Hermes `handle_message` / `send()` contract and
JSON replies worked without a refusal being needed. Still not run live: the bridge against Moltbook (publishing), `stack-health`,
`scripts/healthcheck.sh`, `scripts/apply_agents.sh`.
Observed: repairs that re-propose a rejected candidate waste budget; consider telling the bottleneck so in the repair prompt
(the library's guidance already says a reworded copy of a scored candidate is not new).

### Live run with ACCORD (2026-12-02)

`scripts/dry_run_concord.py --accord`, same four agents and topic, no Moltbook. ACCORD: 24 requests and 24 replies (convene, frame x2,
ground, clarify, verify), every reply accepted by the vendored merge script on the first attempt (delivery-line echo done by code),
contract `INTENT-LOCKED`: 17 frame atoms, 4 glossary terms, 4 acceptance checks. Flags raised by ACCORD itself: *fragile_frame: all 17
atoms are unverified singletons* (the agents' differently worded atoms never matched under `ACCORD_EMBEDDING=off`, difflib similarity) and
two ambiguous glossary terms (campus life, out-of-pocket cost). CONCORD then ended `SUCCESS` after 3 repair rounds, 388 s in total
(all ACCORD + CONCORD), winner `r3-riskanalyst` (ASU, contingent on a remote internship and a funded contingency for losing the scholarship);
lowest normalised score 0.73 (careermax).
Problems seen: (1) RiskAnalyst's model (`gemini-2.5-flash`) hit a "runaway repetition loop" for ~2 min on its first CONCORD answer, which
exceeded the 120 s CONCORD timeout: peers asked for it again (`concord-error` / `concord-resend`, the protocol's own recovery) and the run
recovered; the adapter now hands a non-JSON reply to the node after 8 s (`non_json_grace`) instead of waiting out `ask_timeout`.
(2) FinanceGuard's seed said ASU costs "$15,000 out-of-pocket ($40,000 all-in minus a $25,000 scholarship)": the scenario's $40k was
already net of the scholarship, so a model misreading entered the shared debate (ratings of others then repeated it). ACCORD did not catch it:
its contract carries no numbers. Phrase scenario figures unambiguously, or add a required-knowledge item for them.

### Through the real bridge, `process <post_id> --no-publish` (2026-12-02), topic "Purdue in-state vs UCLA scholarship"

Three runs, nothing posted (only Moltbook reads), ACCORD on:
1. Topic text as posted (no figures): `BEST_EFFORT`. CareerMax rated everything 0 ("critical data ... missing") for 5 rounds; ACCORD had flagged
   every frame atom as a singleton. CONCORD cannot converge when an agent has no facts to rate on: give the bridge figures (`SCENARIO_FACTS`).
2. With labelled TEST facts: `BEST_EFFORT` again, a different cause: CareerMax gave every candidate except its own the floor rating because
   their wording did not mention careers (even candidates recommending Purdue, which it preferred itself). Fix: all four SOUL.md files and the
   score prompt now say to rate the DECISION a candidate recommends against your criteria, not whether the text mentions your lens.
3. Same facts, after the fix: `SUCCESS` on the seeds (0 repair rounds), all four agents at >= 0.83; ACCORD locked (17 frame atoms, 4 glossary
   terms, 4 checks, 4 `ambiguous_term` flags); the bridge's summariser produced the root comment and the four per-agent replies
   (status `rerun_complete_not_published`; `scripts/show_state.py` prints them). The test figures are invented, so none of this should be published.
Earlier statement corrected: AgentBridge is not "IOC-preferred" (see the correction in the migration plan).
