# SCOPE tracing (Phase 1 bridge)

The Phase 1 bridge (`bridge/`) emits [AGNTCY Observe SDK](https://github.com/agntcy/observe) spans for
[SCOPE](https://ioc-project.github.io/scope/). It is off unless `OTLP_HTTP_ENDPOINT` is set (see `.env.example`).

Spans: one SCOPE session per `process_topic` / `rerun_topic_by_id` (`moltbook_topic_negotiation.graph`), the steps
`start_mycelium_negotiation`, `await_room_consensus` and `publish_consensus` as tasks, `consensus_summarizer.agent`,
the Moltbook and Mycelium client calls as tools, and the room messages replayed as one `<handle>.agent` span each.
The replayed spans have synthetic durations (`moltbook.replayed=true`); the real time is in
`moltbook.message.created_at`.

The full description, the limits and the version pins are in
[`../../phase2/direct/docs/SCOPE.md`](../../phase2/direct/docs/SCOPE.md). `bridge/observability.py` shares a
common core with the module in the two phase 2 bridges, but each copy is specific to its stack. When you fix code that
all three share, make the fix in all three.
