# SCOPE shows ACCORD and CONCORD (direct stack) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every post the direct stack processes, stock SCOPE (latest `main`, built from source) lists ACCORD and CONCORD as enabled and activated and stores their metrics, because the bridge runs the real upstream initiator scripts and records each run as a `run_skill_script` call.

**Architecture:** A new `bridge/skill_calls.py` runs a protocol script as a subprocess and records it as one `run_skill_script` tool span. The ACCORD runner keeps the vendored 45dd6cf script; the CONCORD runner is replaced by one that drives the concord-initiator 0.2.0 script; the four agents' `concord_room` plugin drives the concord-receiver 0.2.0 script instead of `ioc_concord.Agent` 0.3.0. `scripts/up.sh` builds SCOPE from source with both protocol flags on.

**Tech Stack:** Python 3.11 stdlib (`subprocess`, `unittest`), AGNTCY Observe SDK 1.0.56 (existing `bridge/observability.py`), Hermes plugin API, Docker Compose, SCOPE `main` (`a116325` or later).

**Spec:** `docs/superpowers/specs/2026-12-14-scope-cognition-protocols-design.md`

All paths below are relative to `phase3-ioc-protocol/direct/` unless they start with `docs/`. Unit tests are stdlib `unittest`, run from `bridge/` (`python3 -m unittest tests.<module> -v`) or `hermes/` (`python3 -m unittest tests.<module> -v`), like the existing ones.

## Global Constraints

- Upstream sources: `https://github.com/ioc-project/cognition-protocols`. ACCORD initiator at `45dd6cff9fa4188c5aa8de40bfdcf963bd1643cd` (already vendored). concord-initiator 0.2.0 and concord-receiver 0.2.0 at `22d36f8` (`protocols/concord/skills/concord-{initiator,receiver}/`). `ioc-concord` 0.1.0 at `fb0b674` (`packages/ioc-concord/src/ioc_concord/`). Copied **unmodified**; commits recorded in `vendor/README.md`.
- Skill labels recorded: exactly `l9-accord-initiator` and `l9-concord-initiator`. Tool name recorded: exactly `run_skill_script`. No `activate_skill` span and no skill list in any system prompt are recorded.
- Recorded arguments: JSON object `{"skill", "script", "args": [str, ...], "stdin": str}`; `script` is `accord_initiator.py` or `concord_initiator.py`; for ACCORD `args[0]` is the subcommand. Recorded result: JSON object `{"exit_code": int, "stdout": str, "stderr": str}`. Real start and end times. Never truncated.
- The recorded `stdout` is the script's own output, byte for byte. Nothing the bridge computes is written into it.
- SCOPE flags: `FF_COGNITION_PROTOCOLS=true`, `FF_COGNITIVE_OBSERVABILITY=true`.
- Runs that end without `SUCCESS` publish nothing, as today.

## Review Focus

- **A script exits non-zero or prints unparseable output** (bad reply, version error): the call is still recorded with its real exit code and output, and the run fails cleanly with the script's error in the log. Test in Task 2.
- **A participant never answers** (CONCORD): the runner calls `mark-missing` after `reply_timeout`, and the run still reaches `BEST_EFFORT` or `SUCCESS`; it never hangs past `overall_timeout`. Test in Task 4.
- **Observability off** (no `OTLP_HTTP_ENDPOINT`): scripts still run and the protocols work; nothing is recorded and nothing errors. Test in Task 2.
- **Long outputs** (verify output with the locked contract, `handle` stdin with four scores and reasoning, several KB): recorded whole. Test in Task 2 with a 50 KB stdout.
- **A non-CONCORD message on the bus** (SCOPE session markers, ACCORD envelopes, chat): the 0.2 receiver node ignores it without asking the model. Test in Task 5.

---

### Task 1: Spike — can ACCORD run by phase commands with the upstream request texts?

Decision gate, no production code. The design wants each ACCORD merge as its own `roster` / `frame` / `glossary` / `verify` call (SCOPE's `AccordPhaseCoverage` counts only those). In 45dd6cf, only `init --task` + `handle` produce the request texts and `<accord-delivery>` lines; phase commands take `--responses` and produce no requests.

**Files:**
- Create: `docs/superpowers/spikes/2026-12-14-accord-phase-mode.md` (findings)

- [ ] **Step 1:** In a scratch copy of the state, run `init --task` and feed one round of scripted CONVENE replies; then try `roster --responses <file>` on the same state and check whether `handle`/`current_action` still yields the FRAME requests with valid delivery lines afterwards (the state keys `handle_replies`, `issued`, `roster`, `frame_rounds`).
- [ ] **Step 2:** Repeat for frame (2 rounds), glossary (with and without CLARIFY) and verify, until either a locked contract or a dead end.
- [ ] **Step 3:** Write the findings: either the exact call sequence (which command after which reply, which state is shared), or "not possible without the bridge writing the request texts".
- [ ] **Step 4: STOP and report to the user.** If not possible, the user chooses between (a) keep `handle` mode, with `AccordPhaseCoverage` = 0.2 (only `init` counted) and every other ACCORD metric intact, or (b) the bridge writes the phase requests from the skill's templates. Task 6 follows that choice.
- [ ] **Step 5: Commit** the findings file.

### Task 2: `run_skill_script` recorder

**Files:**
- Create: `bridge/skill_calls.py`
- Test: `bridge/tests/test_skill_calls.py`

**Interfaces:**
- Consumes: `observability.call_tool(name, fn, **inputs)`, `observability.is_enabled()`.
- Produces:
  - `@dataclass ScriptRun: exit_code: int; stdout: str; stderr: str`
  - `run_skill_script(skill: str, script_path: str, args: Sequence[str], stdin: str = "", env: Optional[Mapping[str, str]] = None, timeout: float = 120.0, python: str = sys.executable) -> ScriptRun` — runs `[python, script_path, *args]`, feeds `stdin`, records one tool span named `run_skill_script` with arguments `{"skill", "script": basename(script_path), "args", "stdin"}` and result `{"exit_code", "stdout", "stderr"}`.

- [ ] **Step 1: Write the failing tests** (`unittest`, a tiny echo script written to a temp dir, and a fake `call_tool` patched into `skill_calls` that captures `name`, the inputs and the return value):
  - `test_records_one_span_with_exact_shape`: name == `"run_skill_script"`; inputs == `{"skill": "l9-concord-initiator", "script": "echo.py", "args": ["init", "--agents", "a,b"], "stdin": "x"}`; recorded result is a dict with keys exactly `exit_code`, `stdout`, `stderr`.
  - `test_stdout_is_verbatim`: script prints `"Phase: Anchor\n<x a=\"1\"/>\n"`; `ScriptRun.stdout` and the recorded `stdout` equal it byte for byte.
  - `test_nonzero_exit_is_recorded_not_raised`: script exits 3 with stderr `"bad"`; returns `ScriptRun(3, "", "bad\n")`; span recorded.
  - `test_large_output_not_truncated`: 50 000-character stdout recorded whole.
  - `test_observability_off_still_runs`: with `call_tool` falling through (observability disabled), the script runs and the result is returned.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_skill_calls -v` from `bridge/`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `bridge/skill_calls.py`. The recorded result is what the wrapped function returns; make it return the dict and convert to `ScriptRun` outside `call_tool`. Check the SDK's attribute size limits on the tool span (`ioa_observe` serialisation and any `OBSERVE_*_MAX_CHARS` in `observability.py`); raise or bypass any cap that would cut these spans.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `bridge/skill_calls.py bridge/tests/test_skill_calls.py`.

### Task 3: Vendor CONCORD 0.2 and ship it to bridge and agents

**Files:**
- Create: `vendor/concord-0.2/concord-initiator/` (whole skill folder), `vendor/concord-0.2/concord-receiver/` (whole skill folder), `vendor/concord-0.2/ioc_concord/` (ioc-concord 0.1.0 package)
- Modify: `vendor/README.md`, `bridge/Dockerfile`, `bridge/.dockerignore` (allow-list), `hermes/agent-seed.sh`, `docker-compose.yml` (comment only if mounts already cover `./vendor`)
- Test: `bridge/tests/test_vendor_concord02.py`

**Interfaces:**
- Produces: in the bridge image `/app/_vendor/concord-0.2/concord-initiator/scripts/concord_initiator.py`; in each agent `$HERMES_HOME/plugins/concord_room/_vendor/concord-0.2/concord-receiver/scripts/concord_receiver.py`; local path resolution helper `concord02_path(kind: str) -> str` in `bridge/skill_calls.py` (`kind` is `"initiator"` or `"receiver"`; searches `_vendor/concord-0.2` then `../vendor/concord-0.2`).

- [ ] **Step 1: Write the failing test** `test_vendor_concord02`: both scripts exist via `concord02_path`; `concord_initiator.py init --help` exits 0 and mentions `--agents`; `concord_receiver.py --help` lists `handle` and `answer`; the initiator script's imports resolve (`ioc_concord` 0.1.0 importable with `__version__ == "0.1.0"` if the script imports it; if the script is self-contained, assert it runs with `-I`).
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Copy the three folders from the commits in Global Constraints with `git show`/`git archive` (no edits); add `concord02_path`; extend the bridge Dockerfile `COPY --from=vendor concord-0.2 /app/_vendor/concord-0.2` and the allow-list; in `agent-seed.sh` copy `$VENDOR/concord-0.2` into the plugin's `_vendor`. Record the commits and "unmodified" in `vendor/README.md`.
- [ ] **Step 4:** Run the test; `docker compose build bridge` succeeds. Expected: PASS / build OK.
- [ ] **Step 5:** Commit.

### Task 4: Bridge CONCORD runner on the 0.2 initiator script

**Files:**
- Create: `bridge/concord_script_runner.py`
- Test: `bridge/tests/test_concord_script_runner.py`

**Interfaces:**
- Consumes: `run_skill_script`, `concord02_path` (Task 2–3); the existing `HttpBus` interface (`post(sender, text) -> int`, `fetch(after) -> (msgs, cursor)`, `last() -> int`) and `task_span` from `observability`.
- Produces: `class ConcordScriptRunner` with the **same constructor parameters and `run(topic, context, x_reject, x_ideal, params=None, on_started=None) -> Dict[str, Any]`** as `concord_runner.ConcordRunner`, and the same payload keys the bridge reads today: `topic, protocol, coordination_session_id, session{state,status,reason}, plan{protocol,outcome,winning_candidate,normalised_scores,repair_rounds}, messages, expected_agents, context, status`. Status values as today: `session_complete`, `session_best_effort_no_public_summary`, `session_failed_no_public_summary`, `bridge_timeout_no_public_summary`. No `concord_run` key.
- Helper: `parse_output(stdout: str) -> ScriptStep` with `status: str` (`SEND|NONE|ASK|ERROR`), `blocks: List[Tuple[List[str], str]]` (recipients, text from each `--- to:` block), `phase: Optional[str]`, `outcome: Optional[str]` (`SUCCESS|BEST_EFFORT`), `complete: bool` (`RUN COMPLETE` seen), `state_path: Optional[str]` (from `init`).

- [ ] **Step 1: Write the failing tests.**
  - `test_parse_output_*`: from real stdout captured once from the 0.2 script (save fixtures under `bridge/tests/fixtures/concord02/`): `init` output yields `state_path`; a `handle` SEND output yields its blocks with recipients; a final output yields `complete=True` and `outcome="SUCCESS"`.
  - `test_runs_to_success_with_scripted_receivers`: an in-memory bus (as `MemBus` in `test_concord_runner.py`) and four scripted participants that each drive the **real 0.2 receiver script** and answer `STATUS: ASK` with fixed JSON (anchors 0/100, seeds, scores that make one seed clear τ=0.6); runner returns `status == "session_complete"`, `plan.outcome == "SUCCESS"`, and the captured `run_skill_script` calls start with `args[0] == "init"` and contain at least one `handle` call whose `stdin` is a participant's reply verbatim.
  - `test_silent_agent_marked_missing`: one participant never answers; runner calls `mark-missing` (captured args contain `"mark-missing"`) and ends `SUCCESS` or `BEST_EFFORT` before `overall_timeout`.
  - `test_init_error_fails_cleanly`: script exits non-zero on `init` (bad schema); status `session_failed_no_public_summary`, no bus posts.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `init` arguments: `--quiet --agents <the four> --satisfaction-threshold <params["tau"] or 0.6> --schema <the bridge's current DEFAULT_SCHEMA as JSON Schema string> --context <context> --x-reject <x_reject> --x-ideal <x_ideal>` plus budget if `init --help` offers it (map from `params`). Then `--state <path> handle` with empty stdin for the first message; post each SEND block's text to the bus as `bridge`; for every new bus message not from `bridge`, `--state <path> handle` with the message text as stdin; after `reply_timeout` with an agent still awaited, `mark-missing` with that agent as the script's help specifies. Keep the SCOPE phase spans (`task_span`) keyed off the `Phase:` lines. Winner and scores come from the final stdout and the transcript (reuse `transcript()`/`normalised()` from `concord_runner.py` only if they parse 0.2 XML; otherwise write the 0.2 equivalents here).
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit.

### Task 5: Participants drive the 0.2 receiver script

**Files:**
- Create: `hermes/agents/common/plugins/concord_room/receiver02.py`
- Modify: `hermes/agents/common/plugins/concord_room/adapter.py` (use `ReceiverNode` instead of `ConcordNode` for CONCORD), `hermes/agents/common/config.template.yaml` (system prompt wording only if the 0.2 tasks need it)
- Test: `hermes/tests/test_receiver02.py`

**Interfaces:**
- Produces: `class ReceiverNode(me: str, broadcast: Callable[[str], Awaitable[None]], ask: Callable[[str, str], Awaitable[str]], script_path: str, state_dir: str)` with `async on_message(text: str, sender: str) -> None` and `async run_forever() -> None` (the adapter's existing call sites). On a CONCORD message: run `concord_receiver.py --me <me> handle` with the text on stdin (env pointing the script's state at `state_dir`); `STATUS: SEND` → broadcast the rest; `STATUS: ASK` → `ask(<prompt built from the task text>, run_id)`, `extract_json` the answer, run `answer '<json>'` (the script's JSON form), repeat on `ASK` with the refusal reason at most 2 times, broadcast the `SEND`; `NONE` → nothing; `ERROR` → log.
- Keeps: the ACCORD path in `adapter.py`/`accord.py` unchanged; `extract_json` from `node.py`.

- [ ] **Step 1: Write the failing tests** with a fake `ask` returning fixed JSON and a fake `broadcast` collecting texts, using the real 0.2 initiator output (fixtures from Task 4) as input:
  - `test_anchor_request_answered`: init/anchor message in → one `ask` call → one broadcast starting with the 0.2 anchor reply element.
  - `test_refused_answer_retried_with_reason`: first `ask` returns an anchor outside 0–100 → second prompt contains the script's refusal text → valid answer broadcast.
  - `test_non_concord_text_ignored`: `[scope-session: x]`, an `<accord-request …>` envelope and plain chat → no `ask`, no broadcast.
- [ ] **Step 2:** Run from `hermes/`. Expected: FAIL.
- [ ] **Step 3:** Implement `receiver02.py`; switch the adapter. The prompt keeps today's rule text (role from SOUL.md, one JSON object, the repair rule) and adds the script's task text verbatim.
- [ ] **Step 4:** Run the new tests and `tests.test_scope_marker`. Expected: PASS. Then rerun Task 4's success test end to end with `ReceiverNode`s instead of scripted participants (fake model). Expected: PASS.
- [ ] **Step 5:** Commit.

### Task 6: ACCORD script calls recorded as skill calls

Follows the user's choice from Task 1.

**Files:**
- Modify: `bridge/accord_runner.py`
- Test: `bridge/tests/test_accord_runner.py` (extend), `bridge/tests/test_accord_phase_spans.py` (adjust)

**Interfaces:**
- Consumes: `run_skill_script` (Task 2).
- Changes: `AccordRunner._cli(*args) -> Dict[str, Any]` runs the vendored `accord_initiator.py` through `run_skill_script(skill="l9-accord-initiator", script_path=self.script, args=list(args), env={..., "ACCORD_STATE": self.state_path, "ACCORD_EMBEDDING": ...})`. The state path goes in `$ACCORD_STATE` (the script reads it, `vendor/accord/accord_initiator.py:28`), not `--state`, so the recorded `args[0]` is the subcommand, which is what SCOPE reads as the phase. The subprocess now runs the script directly, not through `accord_runner.py main` (which applied the patches).
- `patch_not_applicable` and `patch_similarity` no longer run inside the recorded call. The not-applicable fix moves to the participants' ACCORD prompt (`concord_room/accord.py` FRAME/GROUND notes: "answer with a definition, never 'not applicable'") and to the bridge's own use of the contract (`render_contract` skips `unused` terms as today). `_move_past_clarify` stays (it edits state, not output) but its use is logged.

- [ ] **Step 1: Write the failing tests:** a run against scripted ACCORD participants (existing fakes in `test_accord_runner.py`) records spans whose arguments have `skill == "l9-accord-initiator"`, `script == "accord_initiator.py"`, `args[0] == "init"` for the first call, and (if Task 1 chose phase mode) `roster`, `frame`, `glossary`, `verify` each at least once; the recorded `stdout` of the locking call parses as JSON with `data.locked_intent_contract.status == "INTENT-LOCKED"`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run all `bridge/tests`. Expected: PASS.
- [ ] **Step 5:** Commit.

### Task 7: Wire the bridge to the new runners

**Files:**
- Modify: `bridge/bridge_service.py`, `bridge/observability.py` (remove the `concord_run` replay record and any span written only for the local SCOPE `wire` detector), `.env.example`
- Test: `bridge/tests/test_post.py` / `test_publish.py` (adjust as needed), new `bridge/tests/test_protocol_driver.py`

**Interfaces:**
- `PROTOCOL_DRIVER` env: `scripts` (default) uses `ConcordScriptRunner`; `legacy` uses `ConcordRunner` 0.3.0 — keep only if the 0.3.0 participants can coexist with Task 5; otherwise drop `legacy` and say so in `.env.example`.

- [ ] **Step 1: Write the failing test** `test_protocol_driver`: default builds `ConcordScriptRunner`; `PROTOCOL_DRIVER=legacy` builds `ConcordRunner` (or raises a clear error if dropped).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement; remove the `{"concord_run": …}` `record_turn` and its builder if nothing else reads it.
- [ ] **Step 4:** Run all `bridge/tests` and `hermes/tests`. Expected: PASS.
- [ ] **Step 5:** Commit.

### Task 8: Latest SCOPE with both protocol views on

**Files:**
- Modify: `scripts/up.sh`, `.env.example`, `README.md`, `HOW_TO_RUN.md`, `docs/RUNBOOK.md`, `../SCOPE.md`

- [ ] **Step 1:** `up.sh`: build SCOPE from its checkout by default (keep `--build-scope` accepted; add `--scope-images` to use released images), check the SCOPE checkout is at or after `a116325` and warn if not, and pass `FF_COGNITION_PROTOCOLS=true FF_COGNITIVE_OBSERVABILITY=true` (remove `SCOPE_COGNITION_PROTOCOLS_TAB`).
- [ ] **Step 2:** Run `bash -n scripts/up.sh`. Expected: no output.
- [ ] **Step 3:** Docs: SCOPE clone at `main`; SCOPE `.env` needs `LLM_API_KEY`, `LLM_MODEL_NAME`, `LLM_BASE_MODEL_URL` for the judge metrics; the honesty rule from the spec (the bridge runs the initiator scripts and labels them as `l9-*` skill calls); versions table; what the UI shows (metrics list, not the per-phase tables); remove "tab hidden" and "Do not fake the skill calls".
- [ ] **Step 4:** Commit.

### Task 9: Live verification

- [ ] **Step 1:** Update the SCOPE clone to `main` (ask the user before touching it), `scripts/up.sh --no-watch`.
- [ ] **Step 2:** `docker compose run --rm --no-deps bridge process <post_id> --no-publish`. Expected: ACCORD locks; CONCORD ends `SUCCESS` or `BEST_EFFORT`.
- [ ] **Step 3:** Neo4j: `MATCH (r:CognitionProtocolReport)-[:reportsOn]->(s:Session {id: '<session>'}) RETURN r.protocolsEnabled, r.protocolsActivated` — both list `accord` and `concord`. `MATCH (r:CognitionProtocolExecutionReport)<-[:measures]-(m:MetricResult) RETURN r.protocol, m.name, m.value` — includes `AccordConverged`, `AccordPhaseCoverage`, `ConcordReachedEnd`, `ConcordCommitted` and the CONCORD per-phase token metrics.
- [ ] **Step 4:** UI: Applications → app → Inspect → session: L9 Protocols tab shows both protocols with metrics; Cognitive Observability tab populated. Screenshot both for the user.
- [ ] **Step 5:** If a metric is missing, run `cognition-protocols-worker-cli --run-once --input msg.json --output out.json` with `{"session_id": "<session>"}` inside the worker container and read the skip reason; fix and repeat.
