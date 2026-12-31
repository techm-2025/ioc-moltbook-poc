# SCOPE tracing (Phase 1 bridge)

The Phase 1 bridge (`bridge/`) emits [AGNTCY Observe SDK](https://github.com/agntcy/observe) spans for
[SCOPE](https://ioc-project.github.io/scope/). It is off unless `OTLP_HTTP_ENDPOINT` is set (see `.env.example`).

Spans: one SCOPE session per `process_topic` / `rerun_topic_by_id` (`moltbook_topic_negotiation.graph`), the steps
`start_mycelium_negotiation`, `await_room_consensus` and `publish_consensus` as tasks, `consensus_summarizer.agent`, and
the Moltbook and Mycelium client calls as tools.

The agents' turns are recorded when the negotiation ends, also when it fails, from the messages Mycelium keeps in the
coordination session (the room itself holds only the mission and the result):

- one `<handle>.agent` span per turn. A round goes to all four agents with the same offer, so it is one
  `CognitiveEngine.agent` turn;
- an answer links to the round it answers, the next round to all answers before it, so SCOPE does not guess an order;
- each turn has a `moltbook-replay.chat` model call with the same text. SCOPE reads claims only from model calls, so
  without it a session has no cognitive failures. No model is called for it.

Limits: durations are synthetic (`moltbook.replayed=true`; the real time is in `moltbook.message.created_at`). The agents'
own model calls and tool use are not recorded. A closing text that arrives after the next round is linked to that round.

To run it next to SCOPE on one machine, set in `.env`:

    CFN_MGMT_PORT=9010
    OTLP_HTTP_ENDPOINT=http://host.docker.internal:4318

Check without sending anything: `docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_scope.py`.

The full description, the limits and the version pins are in
[`../../phase2/direct/docs/SCOPE.md`](../../phase2/direct/docs/SCOPE.md). `bridge/observability.py` shares a
common core with the module in the two phase 2 bridges, but each copy is specific to its stack. When you fix code that
all three share, make the fix in all three.
