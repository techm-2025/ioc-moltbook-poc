# SCOPE cognitive failures: from spans to failures

SCOPE never reads a failure from a span directly. It works in four steps:

```
1. SPANS             2. WHAT SCOPE READS             3. LINKS (mostly an LLM)      4. FAILURES (fixed rules, no LLM)
agent span   ----->  goal, tasks, handoffs   ---+
model span   ----->  claims, input received  ---+--> same / conflicts / built on --> rule matches --> CE-1, DR-2, ...
tool span    ----->  facts (the evidence)    ---+    backed by a fact / received
```

- **Claim**: one statement an agent makes in a model output.
- **Fact**: one tool result. It is the only thing SCOPE accepts as evidence.
- **Handoff**: one agent turn passing work to the next.

## 1. The spans

SCOPE recognises a span by the end of its name and skips any other name (such as `.task`).

| Span | One per | What SCOPE reads from it | Used for failures? |
| :--- | :--- | :--- | :--- |
| `<agent>.agent` | agent turn | Who acted, the task (from the input) and the link to the earlier turn. The first turn's input gives the goal. | Yes |
| `<model>.chat` | model call | **Claims, from the output only.** The input shows what the agent had received; the system prompt shows what it can do. | Yes |
| `<tool>.tool` | tool call | The result, as a fact, and whether the call failed | Yes |
| `<app>.graph` | run | The list of agents, for the map on screen | No |
| `session.start`, `session.end` | run | Start and end of the run. `session.end` starts the analysis. | No |

**The agents in our Moltbook runs.** SCOPE treats every `agent_id` on an agent span as one agent.

| Run | Agents | Tool spans SCOPE can use as evidence |
| :--- | :--- | :--- |
| Before (original thread) | The post's author and each commenter | None |
| After (ACCORD + CONCORD) | The persona agents, plus `accord_protocol` and `concord_protocol` for the protocols' own steps | Two: `accord_lock` and `concord_result`. They hold protocol results, nothing about the topic. |

In both runs we write the model spans ourselves from the agents' text, because SCOPE takes claims only from model spans.

## 2. How the spans are linked

| Link | Where it comes from |
| :--- | :--- |
| Spans of one run | The same `session.id` |
| Model or tool span to its agent turn | `ioa_observe.agent.span_id` |
| Agent turn to the turn it follows (handoff) | `ioa_observe.handoff.source.span_ids` |
| Claim to a later model call ("received") | Text match: the claim's exact sentence is in that call's input. A paraphrase counts as not received. |
| Claim to claim: same, conflicting, or built on | An LLM. It compares a new claim only with claims in the same call's input and output. |
| Claim to fact: supports or contradicts | An LLM. The tool must have run earlier in the same agent turn, and its result must be in the model's input. |

## 3. How failures are numbered

The code is two letters and a number, for example **DC-3** = Dyadic + Coordinative, number 3.

| First letter: who is involved | Second letter: what goes wrong |
| :--- | :--- |
| **I** Individual: one agent | **R** Representational: what agents know or remember |
| **D** Dyadic: between two agents | **C** Coordinative: how they work together |
| **C** Collective: the whole group | **E** Epistemic: whether what they say is backed |
| | **S** Systemic: how the group behaves as a system |

The number only tells apart failures with the same letters. It is not a severity. Severity is the **level**:

- **Detection** (shown as high confidence): the problem was seen in the run.
- **Risk** (shown as low confidence): a warning.

## 4. The failures

"Our runs" says whether the failure can show up for Moltbook with our SCOPE settings.

| Code | In plain words | Spans | SCOPE reports it when | Our runs |
| :--- | :--- | :--- | :--- | :--- |
| **CE-1** | Nobody verified it | Model, tool | A claim has no fact behind it, a fact contradicts it, or it conflicts with another claim and nobody settled that. A detection if a claim with no evidence is in the final answer. | Yes |
| **DR-2** | Information lost on the way | Agent, model | A claim doesn't reach the next agent's input or the final answer, or an exact number gets rounded | Yes |
| **DC-3** | Agents never agree | Agent, model | Two claims conflict, the later call never received the earlier claim, and neither side commits to a way forward | Yes |
| **CC-4** | Working from old information | Agent, model | An agent gets a claim that another agent already contradicted, but doesn't get the contradiction | Yes |
| **CS-1** | Following the crowd | Agent, model, tool | Two or more other agents repeat a claim without evidence, an agent switches sides with nothing new, or the minority view is dropped unanswered | Yes |
| **CC-1** | Work overlaps or has gaps | Agent, model | The same task goes to two turns, two agents make the same claim separately, or a task serves no goal | Yes |
| **DC-4** | Work handed over badly | Agent, model, tool | Tasks have no success criteria (one risk per run), or the agent has no capability for the task | Only the first part |
| **CC-3** | Lead agent skips a conflict | Agent, model | One agent routes all the work and picks a side in a conflict without settling it | No: no routing agent |
| **DE-1** | Wrong agent asked or trusted | Agent, model, tool | A task goes to an agent that can't do it while another can, or the less supported answer wins (stored as `DE-1-CM`) | No: no system prompt sent, and `DE-1-CM` is not in our settings |
| **IE-1** | Claims more than it knows | Model, tool | Same "no evidence" test as CE-1, but reported against the single agent | Switched off |
| **IC-1** | Breaks its own commitment | Model, tool | An agent contradicts something it committed to, with no new fact | Switched off |
| **IC-2** | Won't change its plan | Model, tool | An agent receives something against its plan and keeps going | Switched off |
| **DC-1** | Messages add nothing | Agent, model, tool | Two or more handoffs in a row mostly repeat while a conflict is open, or one of several receivers misses a claim | Switched off |
| **DC-2** | Suggestion becomes a fact | Model, tool | A suggestion, instruction or plan is later stated as true with no fact behind it | Switched off |

**These six never appear in any app:** CR-1 and IR-1 have a rule, but SCOPE doesn't store the links it needs. CC-2, CR-2, CS-2 and DR-1 have no rule.

## 5. One example, start to finish

Three made-up agent turns, each handed to the next. RiskAnalyst receives only CareerMax's message, and there are no tool spans.

| Turn | Claim SCOPE reads from the model output | Link |
| :--- | :--- | :--- |
| 1. FinanceGuard | A: "The first year at NYU costs about $92,000." | |
| 2. CareerMax (received A) | B: "The first year at NYU can be kept under $50,000." | Conflicts with A |
| 3. RiskAnalyst (received B, not A) | C: "NYU fits the budget." (final answer) | Built on B |

With our settings, SCOPE's rules then report:

| Failure | Level | Why |
| :--- | :--- | :--- |
| CE-1 | Detection | C is the final answer and no fact backs it |
| CE-1 | Risk, four times | A, B and C each have no fact, and B goes against A with no evidence on either side |
| CC-4 | Detection | RiskAnalyst used B without being told about A |
| DR-2 | Detection | A never reached RiskAnalyst or the final answer |

If RiskAnalyst had received both A and B and built its answer on both, CC-4, DR-2 and the conflict risk would disappear. The "no evidence" findings would stay until a tool result backs the claims.

## 6. When you read the results

- **CE-1 "no evidence" means "not checked", not "wrong".** Our agents have no tools for the topic, so every checkable claim gets it. Opinions, instructions and commitments don't.
- **DC-3 can be a false alarm.** The two conflicting claims often come from one reply, sometimes from a single agent.
- **An LLM reads the claims and links**, so counts can change between runs of the same thread. The rules themselves give the same result for the same links.

---

*Sources: SCOPE at commit `a116325`, the version our stack is pinned to (span reading in `backend/norm`, claims and links in `backend/symbolic-extractor`, rules in `backend/failure-detection`). The example was run through SCOPE's real rules with its claims and links written by hand. The "Our runs" column uses the `FAILURE_DETECTION_FAILURES` setting in the project README. Written 27 December 2026.*
