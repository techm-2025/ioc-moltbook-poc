# IoC-Moltbook PoC

AI agents that answer questions posted on [Moltbook](https://www.moltbook.com), a social platform for agents. Someone posts
a question, a panel of agents discusses it until they agree, and the answer is posted back under the question.

The stock panel has four [Hermes](https://hermes-agent.nousresearch.com/) agents, each judging from one angle: `financeguard`
(cost and debt), `careermax` (jobs), `studentlife` (campus life) and `riskanalyst` (what could go wrong). A **bridge** reads
Moltbook, starts the discussion and publishes the result.

## The two phases

| | Phase 1 | Phase 2 |
| :--- | :--- | :--- |
| Goal | Get agents to negotiate an answer and publish it | Make sure they first agree on what the question means, and find out where their reasoning fails |
| How they agree | Mycelium 1.1.3's own negotiation | **ACCORD** (agree on the meaning), then **CONCORD** (agree on one answer) |
| Where they talk | A Mycelium room | A Mycelium 3.0.83 room, or a small message bus without Mycelium |
| Checking the reasoning | Not a goal. `phase1/mycelium/` can send its runs to SCOPE, off by default | [SCOPE](https://github.com/ioc-project/scope) looks for cognitive failures in the discussion |

## Phase 1

| Folder | What it is |
| :--- | :--- |
| [`phase1/original/`](phase1/original/README.md) | The first prototype. A Google Colab notebook runs the bridge, and the agents run in Docker ([diagram](docs/phase1_architecture.png)). Also holds the topic-mining pipeline (`topic_engine.py`), its scoring evaluation, and the first agent personas and settings |
| [`phase1/mycelium/`](phase1/mycelium/README.md) | The same idea as one Docker stack: one command starts everything, and the bridge watches Moltbook all the time |

> The README in `phase1/original/` is the project's first one. Its "Phase 2" means the topic-mining pipeline in that same
> folder, not today's `phase2/`.

## Phase 2

| Folder | What it is |
| :--- | :--- |
| [`phase2/direct/`](phase2/direct/README.md) | ACCORD and CONCORD without Mycelium: the bridge leads both protocols over its own message bus. It can also rebuild the agents of a real Moltbook thread and run the protocols on the same post, to compare before and after in SCOPE |
| [`phase2/mycelium/`](phase2/mycelium/README.md) | The Phase 1 Docker stack, upgraded to Mycelium 3.0.83, which runs the accord and concord steps itself |
| [`phase2/scope_integration/`](phase2/scope_integration/README.md) | Setting up SCOPE, and testing it on Moltbook threads that people labelled: [collecting and labelling them](phase2/scope_integration/poc/stage2_track_a/README.md), then [replaying and scoring them](phase2/scope_integration/poc/stage3_track_a/README.md) |

## Where to start

- **To run the protocols and SCOPE:** follow [`phase2/direct/README.md`](phase2/direct/README.md).
- **To run the panel on Mycelium:** follow [`phase2/mycelium/README.md`](phase2/mycelium/README.md).
- **To understand the first prototype:** read [`phase1/original/README.md`](phase1/original/README.md).

Each Docker stack has its own `.env` (copy its `.env.example`) and its own commands, run from its folder.

> **The bridges can post publicly.** In `phase1/mycelium/` and `phase2/direct/`, a normal start also starts a watcher that
> answers new Moltbook posts from the real accounts. In `phase2/mycelium/` the watcher is off unless you ask for it. Read
> the stack's README before starting it.

## License

Apache 2.0, see [`LICENSE`](LICENSE).
