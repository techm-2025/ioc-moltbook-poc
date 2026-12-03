> **v3 working copy.** `v3/` started as a copy of `v2/` (Mycelium stack, from `develop-ml-phase1`) and is where Mycelium is replaced by ACCORD + CONCORD. Where these docs say `v2` they mean the original Mycelium stack, now in `v3/` for editing.

# Plan: replace Mycelium with ACCORD + CONCORD (target: `v3/`)

Based on `v3/` as committed on `develop-ml-phase1` / `origin/develop-ml-mycelium-latest`
(`v3/` does not exist on `main`). Research sources are vendor docs only (IOC, Agntcy,
Nous Research, agentskills.io); nothing below has been tested.

## 1. What the research established

| Fact | Confidence |
| :-- | :-- |
| ACCORD (shared intent, 5 phases CONVENE→FRAME→GROUND→VERIFY→LOCK, outputs an Intent Contract) and CONCORD (bottleneck-agent repair rounds until a satisfaction floor, outputs a certificate) are L9 protocols above A2A/MCP/SLIM. They are **not** a transport, room or memory. | high |
| CONCORD has a normative A2A binding: media type `application/vnd.ioc-project.concord+xml`, participants advertise a `concord-participant` AgentCard skill, replies use `INPUT_REQUIRED`. | high (media type 2-1) |
| IOC's adoption mode 1: add protocol skills to existing agents, in-agent (model decides to invoke) or via AgentBridge. CORRECTION: AgentBridge (agntcy/shadi) is a transport and process launcher for separate agent processes, not an IOC-preferred 'deterministic' option; the earlier 'preferred' wording was wrong. | high |
| Hermes loads agentskills.io `SKILL.md` folders from `~/.hermes/skills/` or `skills.external_dirs`; progressive disclosure. Hermes is an MCP client (`mcp_servers`). | high / medium |
| **Not found:** an IOC Python SDK, standalone orchestrator/initiator, or Hermes-ready skills. Repo `github.com/ioc-project/cognition-protocols` was not confirmed. Native Hermes A2A support is unverified. | gap |
| AgentBridge has no Hermes adapter (only `generic-stdio` etc.) and its docs don't mention ACCORD/CONCORD. | medium |
| SCOPE = OTel traces + Neo4j + React UI; Hermes not documented as a source. | medium |

**Consequence:** Mycelium bundles four things (room/messaging, session state, the
CognitiveEngine mediator, memory/plan). ACCORD/CONCORD replace only the *protocol*
(mediator + rules). You must supply the rest yourselves.

## 2. Mycelium → replacement mapping (v2 files)

| Mycelium piece (v2) | Replacement |
| :-- | :-- |
| `mycelium/` stack (backend, DB, CFN services, `setup-room.sh`) | Removed. A small **initiator service** (in `bridge/`) hosts the session. |
| `MyceliumClient` in `bridge/bridge_service.py` (rooms, sessions, plan, messages) | New `CognitionClient` interface: `start(topic) -> session_id`, `events(session_id)`, `result(session_id)`. Keep the bridge's Moltbook, state, solver and publish code untouched. |
| `build_mycelium_mission_message` + `mycelium negotiate` CLI rules | ACCORD initiator builds the Intent Contract inputs from the topic; the `mycelium` CLI rules vanish. |
| CognitiveEngine (round mediation, accept/reject) | CONCORD engine in the initiator: anchors/seed options, collects ratings, bottleneck repair, stop at floor `tau` or budget `B`. |
| `join_session` with per-agent `intent` | ACCORD CONVENE/FRAME: each agent's SOUL lens is its declared intent. |
| `get_room_plan` consensus | CONCORD certificate (+ Intent Contract) → input for `summariser_module.py`. |
| Hermes `plugins/mycelium/` (adapter, SSE, mentions, `post_to_room`) | Retired. Replaced by a thin transport plugin **or** MCP/A2A endpoint (see §4). |
| `agents/common/config.template.yaml`: `mycelium-room` platform, `plugins.enabled: mycelium`, mycelium-specific `system_prompt` | Swap for `skills.external_dirs` + chosen transport; new system prompt about rating/repairing, not `mycelium negotiate`. |
| `agents/*/SOUL.md` "Mycelium negotiation room" wording and CLI rules | Keep lens text; rewrite negotiation section for CONCORD ratings. |
| `agent-seed.sh`, `mycelium-cli.toml`, `scripts/apply_agents.sh`, `up.sh`, `healthcheck.sh` | Drop Mycelium steps; healthcheck checks initiator + agents' AgentCards. |
| `.env.example` (`MYCELIUM_*`) | Replace with `COGNITION_*` (initiator URL, `TAU`, `ROUND_BUDGET`). |
| Mycelium UI `:3000` | New observer UI (§5). |

## 3. Phased migration

**Phase 0 – Seam (no behavior change).** In `bridge_service.py` extract an interface from
`trigger_mycelium` / `poll_for_summary` (the only two call sites, plus `rerun_topic_by_id`).
Mycelium stays behind it. Existing `bridge/tests/` must still pass. Also stop leaking
`mycelium ...` regexes: generalize `FORBIDDEN_PUBLIC_PATTERNS`.

**Phase 1 – Spike the protocol with one agent set, no transport change.**
Read the IOC Getting Started/packaging pages and the CONCORD spec + A2A binding; check
`github.com/ioc-project/cognition-protocols` directly for skills/schemas/helper scripts.
Write `v3/hermes/skills/{accord-participant,concord-participant}/SKILL.md` from the spec if
no official ones exist. Mount via `skills.external_dirs` in `config.template.yaml`.
Exit test: one Hermes agent, given a hand-crafted CONCORD ANCHOR/SEED message, returns a
valid rating.

**Phase 2 – Initiator.** New `v3/bridge/cognition/` (Python): ACCORD runner (barrier per
phase, merge-only model, emits Intent Contract) → CONCORD engine (deterministic scoring/
stop; LLM only for REPAIR via the bottleneck agent). Unit-test the engine without LLMs
using scripted agents. Output shape mapped to what `summarize_consensus_for_moltbook`
already consumes (messages + plan) so publishing code barely changes.

**Phase 3 – Transport.** Choose (decide at Phase 1 exit):
- **A. Initiator drives Hermes through its API/gateway** (closest to today: bridge posts
  a prompt per round, reads the reply). Lowest risk, deterministic; skills still provide
  the protocol knowledge. *Recommended for the PoC.*
- **B. A2A:** run each Hermes behind an A2A server (needs a wrapper; Hermes native A2A is
  unverified) and use the official CONCORD A2A binding.
- **C. AgentBridge `generic-stdio`:** a launcher/transport built for coding-agent harnesses; not used in v3 (the bus plus plugin does the job).

**Phase 4 – Cutover.** Remove `mycelium/` from compose, delete the Mycelium plugin,
run the existing e2e (NYU vs ASU question; v2 reports ~1.5 min to consensus as baseline).
Compare consensus rate, rounds, tokens (bridge already has a token audit).

**Phase 5 (optional) – SCOPE.** Emit Observe-SDK-shaped spans from the initiator only
after the PoC works; budget for Neo4j and extra containers.

## 4. Using Hermes skills (your question)

Yes, and it fits well: skills are plain `SKILL.md` folders, loadable from
`skills.external_dirs`, and cheap in context until matched. Use them for the **participant
behavior** (how to read an ANCHOR/SEED, rate options 0–1 against anchors, write a repair
option when you're the bottleneck, answer in the CONCORD XML). Caveat from IOC itself:
in-agent skills depend on the model choosing to invoke them. The old config already hit
this class of failure (agents skipping or repeating the round command; see the
`busy_input_mode: queue` and guardrail comments). So: keep the **protocol state machine
deterministic in the initiator** and make each round prompt explicitly name the skill and
demand one structured answer. Also note `max_tokens: 250` in the current config will likely
truncate CONCORD XML; raise it.

Persona isolation survives: SOUL.md lens → ACCORD intent, per-agent `user:` attribution
for LiteLLM token accounting stays.

## 5. UI recommendation

| Option | Fit |
| :-- | :-- |
| **Custom FastAPI + SSE page served by the initiator** (timeline of ACCORD phases, each agent's intent, per-round ratings, bottleneck agent, certificate, link to Moltbook post) | **Best for the PoC.** The initiator already owns the event log; ~1–2 days; no new infra. |
| Keep the four Hermes dashboards (`:8641–8645`) | Keep as-is for per-agent debugging; they don't show the negotiation as a whole. |
| SCOPE (official) | Best long-term/IOC-aligned (L9 Protocols view), but Neo4j + Observe-SDK spans, no documented Hermes path. Phase 5. |
| Langfuse / Grafana via OTel | Good for traces/tokens, poor for reading a negotiation. |
| A2A Inspector | Debug tool for A2A endpoints only (relevant if you pick transport B). |

## 6. Risks / open questions

1. No confirmed IOC SDK, skills or reference orchestrator: you may be implementing the
   engine from the spec. Check the GitHub org directly first (two research claims about the
   repo were refuted/unconfirmed).
2. IOC says COGs and the interaction loop are not yet shipped; specs and A2A binding may
   change. Pin a spec version.
3. Hermes A2A support unverified; AgentBridge has no Hermes adapter.
4. CONCORD assumes a floor `tau` and round budget; pick values (v2 currently converges in
   ~1.5 min with 4 agents). Fewer rounds may mean "no certificate" more often; decide what
   gets published then (today: nothing, re-run by command).
5. Model reliability on strict XML output (Gemini 2.5 Flash via LiteLLM). Add schema
   validation and one retry in the initiator.
6. Memory/"room plan": today the plan is cleared per topic (`clear_room_plan`); with no
   Mycelium store, persist session logs yourself (SQLite/JSON in `bridge` state).
7. ACCORD is overkill when intents are fixed lenses; consider running a reduced ACCORD
   (CONVENE + LOCK) for the PoC, then the full five phases.
8. Evidence quality: single-vendor sources, nothing installed or tested.

---

# Addendum: v2-only, Mycelium fully removed (second research run)

**Decision:** remove Mycelium entirely; ACCORD + CONCORD are the only coordination layer.

## New findings (v2 stack)

- The two `outshift-open` images in `v3/mycelium/docker-compose.yml`
  (`ioc-cfn-mgmt-plane-svc:0.1.1`, `ioc-cognition-fabric-node-svc:0.1.7`) have **no public source,
  README or description**; newer packages exist (June 2026). Their APIs cannot be confirmed.
- `ioc-project/cognition-fabric` describes the CFN as a governance/enforcement runtime that routes
  requests to Cognition Engines (CEs). Nothing says it hosts negotiation, ACCORD or CONCORD
  (inference from silence, medium confidence). **Do not assume the swap is CFN configuration.**
- A claim that Mycelium already ships `concord`/`accord` flows was **refuted (0-3)**. Mycelium's
  README describes a code-driven conductor, not a "CognitiveEngine", so v2's pinned 1.1.3 may be
  older than the README; check the pinned version's source before relying on any behavior.
- ACCORD/CONCORD specs live in `ioc-project/cognition-protocols` (`protocols/accord`,
  `protocols/concord`) and are distributed as agentskills.io skills (zip with SKILL.md + scripts)
  via `ai-catalog.json` (`ai-catalog pull`). This is the likely source of the participant skills.
- Hermes: `skills.external_dirs` and `skills.auto_load` are confirmed. Plugin discovery paths are
  **unconfirmed** (claim refuted), so read the installed Hermes 0.23.4 source rather than docs
  before replacing the `mycelium-room` plugin.
- UI: no drop-in replacement exists. SCOPE and the OTel plugin are observability only. Build a
  small FastAPI+SSE page.

## Decision on the CFN images

Default: **remove them with Mycelium** (they sit in Mycelium's compose, have no known role in
negotiation). Keep them only if step 1 below shows ACCORD/CONCORD need CFN. Pin nothing until then.

## File-by-file (v3/)

| File / dir | Action |
| :-- | :-- |
| `mycelium/` (compose, `initdb/`, `scripts/`) | Delete. CFN services removed too unless step 1 says otherwise. |
| `docker-compose.yml` | Drop Mycelium/CFN includes, `MYCELIUM_*` env, `depends_on` on backend; image `ioc-hermes-mycelium:1.1.3` -> `ioc-hermes:<ver>`; add `cognition` (initiator + UI) service; mount skills dir read-only into each agent. |
| `hermes/Dockerfile` | Remove CLI install, docker/systemctl stubs; keep s6 seed hook. |
| `hermes/agent-seed.sh` | Stop installing the Mycelium plugin and `mycelium-cli.toml`; keep SOUL/config rendering; copy skills if not mounted. |
| `hermes/agents/common/plugins/mycelium/*` | Delete (adapter, SSE, route, mentions, post_to_room, plugin.yaml, its SKILL.md). Replace with new skills `skills/accord-participant/`, `skills/concord-participant/` (from `ai-catalog pull`, adapted). Transport: initiator drives agents via the Hermes gateway API (no custom platform plugin) unless Hermes plugin docs show a cleaner hook. |
| `hermes/agents/common/config.template.yaml` | Remove `plugins.enabled: mycelium`, `platforms.mycelium-room`, Mycelium text in `system_prompt`; add `skills.external_dirs` + `skills.auto_load`; keep `busy_input_mode: queue`; raise `max_tokens` above 250. |
| `hermes/agents/*/SOUL.md` | Keep lens; remove "Mycelium negotiation room", handle and `mycelium negotiate` CLI rules; add intent + rating behaviour. |
| `hermes/tests/check_guardrail.py` | Keep; add a skill-invocation check. |
| `bridge/bridge_service.py` | Replace `MyceliumClient`, `build_mycelium_mission_message`, `trigger_mycelium`, `poll_for_summary` with a `CognitionClient`; rename class `MoltbookMyceliumBridge`; fix `FORBIDDEN_PUBLIC_PATTERNS`, token-audit text. |
| `bridge/run_bridge.py` | Rename types/imports only. |
| `bridge/summariser_module.py` | Prompt: consume Intent Contract + CONCORD certificate instead of room plan/messages; drop "Mycelium" wording. |
| `bridge/tests/*` | Update fixtures; add engine tests with scripted agents. |
| new `cognition/` (or inside `bridge/`) | ACCORD runner, CONCORD engine, event log, FastAPI+SSE UI replacing `:3000`. |
| `scripts/up.sh`, `healthcheck.sh`, `apply_agents.sh`, `ask.sh` | Remove Mycelium/CFN checks and room setup; healthcheck new service. |
| `.env.example` | `MYCELIUM_*` -> `COGNITION_*` (`TAU`, `ROUND_BUDGET`). |
| `README.md`, `docs/RUNBOOK.md`, `docs/*.png` | Rewrite architecture text; redraw diagrams. |

## Order of work

1. **Spike (1 day):** read `cognition-protocols/protocols/{accord,concord}`, run `ai-catalog pull`,
   check the CFN images' APIs (`docker run` + `/docs`), read Hermes 0.23.4 plugin loader.
2. Seam in `bridge_service.py` behind `CognitionClient` (Mycelium still behind it).
3. Skills + config; one agent answers a hand-written CONCORD round.
4. Initiator + engine, with scripted-agent tests.
5. Cut over compose; delete Mycelium and plugin; run e2e (baseline ~1.5 min).
6. UI.

## Added risks

- Unknown CFN role may force keeping two closed-source images; decide at spike.
- Plugin discovery unverified for Hermes 0.23.4.
- v2 pins Mycelium 1.1.3; removal is irreversible for the stack, so keep the old compose in git
  history/tag (`pre-accord-concord`).
- Verifiers read READMEs only; specs were not read. Treat all protocol details as unconfirmed
  until the spike.
