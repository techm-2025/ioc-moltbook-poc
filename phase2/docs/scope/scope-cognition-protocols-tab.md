# SCOPE Cognition Protocols tab: how it appears, and how to keep it

SCOPE fills this tab from one thing: **the recorded runs of the ACCORD and CONCORD initiator scripts**. Agents that only talk about a protocol, or follow it in their prompts, do not fill it.

```
1. SCRIPT RUN                 2. TOOL SPAN                 3. SCOPE'S WORKER               4. TAB
bridge runs            --->   run_skill_script.tool --->   skill name  -> Activated  --->  ACCORD dropdown
accord_initiator.py           under an agent span,         args, stdin,                    CONCORD dropdown
concord_initiator.py          with input and output        output      -> the metrics
```

- **Initiator**: the script that leads a protocol. In our stack, the bridge runs it.
- **Receiver**: the instructions or script an agent uses to answer the initiator.
- **Enabled**: the skill was available. **Activated**: the skill was really called.

All our paths below start from `phase2/direct/`.

## 1. The skill and script files we use

They are unmodified copies from the `cognition-protocols` repository, kept in `vendor/`.

| File | Who runs it | Called from | Fills the tab? |
| :--- | :--- | :--- | :--- |
| `vendor/accord/accord_initiator.py` | Bridge | `bridge/protocols/accord_runner.py` | **Yes, ACCORD** |
| `vendor/concord-0.2/concord-initiator/scripts/concord_initiator.py` | Bridge | `bridge/protocols/concord_script_runner.py` | **Yes, CONCORD** |
| `vendor/accord/accord-receiver.SKILL.md` | Each agent, as text in its prompt | `ioc_protocol/accord.py` | No. It produces the replies. |
| `vendor/concord-0.2/concord-receiver/scripts/concord_receiver.py` | Each agent | `ioc_protocol/concord.py` | No. It produces the replies. |

`ioc_protocol` is the agents' plugin in `agents/hermes/common/plugins/`.

Both runners call the scripts through one function, `run_skill_script()` in **`bridge/protocols/skill_calls.py`**. It runs the script and records the call in the shape SCOPE reads. This is the piece that makes the tab work.

## 2. What must be true for the dropdowns to appear

| # | Rule | If it is broken |
| :--- | :--- | :--- |
| 1 | The tab is switched on in SCOPE: `FF_COGNITION_PROTOCOLS=true`, full UI. `scripts/up.sh` does this. | No tab |
| 2 | The run is one session and ends with `session.end`. `@traced("graph", ..., session=True)` does this. | SCOPE does not analyse the run |
| 3 | The script call happens **inside an agent span** (`@traced("agent", ...)` or `call_agent(...)`). | The tab says "No Cognition protocols in this session" |
| 4 | The tool is named `run_skill_script`, so the span is `run_skill_script.tool`. | Same |
| 5 | The skill name starts with `l9-accord-` or `l9-concord-`. We use `l9-accord-initiator` and `l9-concord-initiator`. | Same |
| 6 | The span has the input and output below, as flat JSON. | Activated, but metrics are missing |
| 7 | The CONCORD state file is named `concord-state.json`. The script adds the run's id to it. | CONCORD shows, but with 0 candidates and no satisfaction rows |

The input and output of rule 6 (`run_skill_script()` writes them for you):

| Span attribute | Content |
| :--- | :--- |
| `ioa_observe.entity.input` and `gen_ai.tool.call.arguments` | `{"skill": "l9-concord-initiator", "script": "concord_initiator.py", "args": ["init", ...], "stdin": ""}` |
| `ioa_observe.entity.output` and `gen_ai.tool.call.result` | `{"exit_code": 0, "stdout": "...", "stderr": ""}` |

The tab itself is visible even when no protocol ran. What appears with the protocols is one dropdown for each.

## 3. Which script call fills which rows

**ACCORD.** The first argument of each call is the phase, so each phase needs its own call.

| Call, in order | Phase |
| :--- | :--- |
| `init --specialists ... --key-terms ... --task ...` | Start |
| `roster --responses ...` | Who takes part |
| `frame --responses ...` | What the problem is (up to two rounds) |
| `glossary --responses ...` | What the words mean |
| `verify --responses ... --required-knowledge ... --objective-clauses ...` | Final check. Its output holds the locked contract. |

- Do not use the script's all-in-one `handle` command. It works, but Phase coverage then shows 1 of 5.
- Pass the state file as the `ACCORD_STATE` environment variable, not as `--state`, so that the phase stays the first argument.

**CONCORD.** SCOPE replays the whole run from these calls.

| Call | What SCOPE takes from it |
| :--- | :--- |
| `init --agents ... --satisfaction-threshold ... --schema ... --x-reject ... --x-ideal ... --state ...` | The agents, the threshold and the run's id |
| `handle --state ...` with the agent's reply on **stdin** | The anchors, candidates, scores and repairs |
| `mark-missing <agent> <candidate> --state ...` | Scores that never came |
| The last output, `RUN COMPLETE: outcome ...` | Committed, and the end of the run |

## 4. What each dropdown shows, and what to expect on our runs

A row SCOPE could not calculate is **left out**. It is not shown as 0.

**Top of both dropdowns**

| Row | On our runs |
| :--- | :--- |
| Enabled, Activated | Both yes |
| Activated at | N/A. SCOPE does not return the time. |
| Skills used | `l9-accord-initiator` or `l9-concord-initiator` |
| Agents that used it | "unknown", because our calls sit under a task span inside the agent. The metrics are not affected. |

**ACCORD**

| Section | Rows | On our runs |
| :--- | :--- | :--- |
| Convergence | Converged, Phase coverage, Locked terms, Fabricated locks, Term utilization | Shown |
| | Lock precision, Over-selected terms, Under-selected terms | Shown, but do not rely on them. SCOPE can't read our agents' own definitions, so precision is 0% and every term counts as over-selected. |
| | Lock recall | Left out, for the same reason |
| Intent contract | Canonical contract valid, Contract warnings | Shown |
| | Relayed contract valid | Left out. We hand the contract to CONCORD as plain text, not as `LOCKED_INTENT_CONTRACT: {json}`. |
| Cost | Prompt, Fresh prompt, Cached prompt and Completion tokens | 0. Our model spans carry no token counts. |
| | Contract overhead (three rows) | Left out, same reason as the relayed contract |
| Benefits | Glossary influence, Glossary uptake | Left out. No term with different definitions can be read. |

**CONCORD**

| Section | Rows | On our runs |
| :--- | :--- | :--- |
| Convergence | Committed, Reached the end, All steps followed, All candidates scored, Rounds, Repair rounds, Repairs after mark-missing, Repair budget used | Shown |
| Benefits | Worst-off agent satisfaction, Worst-off agent above threshold, Mean satisfaction, Self-preference gap | Shown. The first three are left out if the worst-off agent's own "worst" and "ideal" ratings are less than 10 points apart. |
| | Satisfied agents, Outcome satisfied, Scores fair, Unfair scores | Need SCOPE's own LLM (`LLM_GATEWAY_API_KEY`, `LLM_GATEWAY_BASE_URL` and `LLM_MODEL_NAME` in SCOPE's `.env`) |
| Cost | Run tokens, Protocol tokens and the per-phase token rows | 0. No token counts. |
| | Protocol share of tokens | Left out |

If CONCORD stops early, only Reached the end, All steps followed and All candidates scored are shown.

## 5. What to do when you change something

| You change | What to do |
| :--- | :--- |
| **An agent's persona, prompt or model** | Nothing for the tab. The bridge makes the script calls, not the agent. |
| **The agents that take part** | The new agent needs the `ioc_protocol` plugin so that it can answer. The bridge passes the names to `--specialists` (ACCORD) and `--agents` (CONCORD). |
| **The bridge code** | Keep every script call going through `run_skill_script()`, inside the `moltbook_bridge` agent span. Never call the scripts with `subprocess` directly. A new file in `bridge/protocols/`, `bridge/tracing/` or `bridge/moltbook/` enters the image by itself; a new folder in `bridge/` must also be added to `bridge/.dockerignore` and to `bridge/Dockerfile`. |
| **The vendored scripts** | Replace the whole folder, update the commit in `vendor/README.md`, run the tests in section 7. Check that `init` still prints `State: concord-state-<id>.json`. |
| **SCOPE's version** | Update `SCOPE_REF` in `.env`, run `scripts/up.sh --scope-only --restart-scope`, then replay a recorded run (section 7). |
| **A third protocol** | SCOPE ignores it until its cognition-protocols worker has a detector for the new skill prefix, and an evaluator for its metrics. That is a change in SCOPE, not here. |

## 6. Adding the tab to a new agent or app

1. Copy `bridge/protocols/skill_calls.py`, `bridge/tracing/observability.py` and `bridge/tracing/span_recorder.py`, the scripts from `vendor/`, and install the tracing packages from `bridge/requirements.txt`.
2. Set `OBSERVE_ENABLED=true`, `OTLP_HTTP_ENDPOINT` to SCOPE's collector (port 4318) and `OBSERVE_APP_NAME` to your app's name.
3. Wrap the run in a session, wrap the leading agent in an agent span, and run the scripts inside it:

```python
from tracing.observability import traced
from protocols.skill_calls import concord02_path, run_skill_script


@traced("graph", "my_app", session=True)      # one session per run, closed with session.end
def run(topic):
    return negotiate(topic)


@traced("agent", "my_agent")                  # the agent span that owns the script calls
def negotiate(topic):
    started = run_skill_script(
        "l9-concord-initiator", concord02_path("initiator"),
        ["init", "--quiet", "--agents", "agent_a,agent_b",
         "--satisfaction-threshold", "0.6",
         "--schema", '{"type": "string", "description": "one plan"}',
         "--context", topic, "--x-reject", "no plan", "--x-ideal", "a plan both accept",
         "--state", "concord-state.json"])    # keep this file name
    if started.exit_code:
        raise RuntimeError(started.stderr or started.stdout)
    return started.stdout                     # the state file and the next command to run
```

This alone makes CONCORD show as Activated. For all the rows, finish the run: call `handle` with no input to get the first message, send it to the agents, and give each reply back to `handle` on stdin. `bridge/protocols/concord_script_runner.py` is the full loop, and `bridge/protocols/accord_runner.py` is the same for ACCORD.

**Not using our helper?** Any framework works if its spans follow section 2.

## 7. Check it

| Step | Command | Cost |
| :--- | :--- | :--- |
| 1. The span shape is right | `python3 bridge/tests/test_skill_calls.py` | Free |
| 2. Each call sits under an agent | `python3 bridge/tests/test_span_tree.py` (takes a few minutes: it keeps retrying a collector that isn't there) | Free |
| 3. The runners make the right calls | `python3 bridge/tests/test_accord_runner.py` and `python3 bridge/tests/test_concord_script_runner.py` | Free |
| 4. The tab fills | `python3 scripts/replay_to_scope.py traces/<session>`, then open the new session in SCOPE | No agent is called. SCOPE's own analysis uses its LLM. |

Replay a run recorded **after** your change. An old recording only shows that SCOPE still works.

## 8. When something is missing

| What you see | Look at |
| :--- | :--- |
| No tab | Rule 1. Restart with `scripts/up.sh --scope-only --restart-scope`. |
| "No Cognition protocols in this session" | First wait: the analysis starts after `session.end` and runs after SCOPE's embedding step. Then rules 3, 4 and 5. Then the logs of SCOPE's `cognition-protocols` container. |
| Activated, but no metrics | Rule 6: the input or output is not flat JSON |
| ACCORD Phase coverage is 1 of 5 | The script was run with `handle`, or `--state` came before the phase |
| CONCORD shows 0 candidates | Rule 7: the state file name. Or the replies were not on stdin. |
| One row is missing | Section 4. Most are expected. |

---

*Sources: SCOPE at commit `a116325`, the version our stack is pinned to (detection in `backend/workers/cognition-protocols-worker`, span reading in `backend/norm`, rows in `backend/api` and `ui`), and the ACCORD and CONCORD metrics at `45dd6cf` and `2878ef7`. Checked by running our bridge code with scripted agents and passing its spans through SCOPE's real span reader, detector and metrics, with no live SCOPE and no LLM. The example in section 6, and breaking rules 3 and 7, were tested the same way. Our code: `develop-ml-scope` at `2db0782`. Written 27 December 2026.*
