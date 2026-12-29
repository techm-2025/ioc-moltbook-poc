#!/usr/bin/env python3
"""Offline test: turn_text.py turns ACCORD/CONCORD wire text into the plain text SCOPE's Conversation tab shows,
and its two copies (bridge, agents' scope_observe plugin) are identical.

    docker run --rm -v <direct dir>:/d -w /d/bridge --entrypoint python ioc-direct-bridge:latest tests/test_turn_text.py
"""
import filecmp
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from tracing import turn_text as T  # noqa: E402

DIRECT = os.path.join(HERE, "..", "..")
PLUGIN_COPY = os.path.join(DIRECT, "hermes", "agents", "common", "plugins", "scope_observe", "turn_text.py")
MARKER = "[scope-session: app_123 trace=3618bde98923331540ed97d1c3bdc930 parent=dad182d100c7fb31]"
FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


def plugin_accord():
    path = os.path.join(DIRECT, "hermes", "agents", "common", "plugins", "ioc_protocol", "accord.py")
    spec = importlib.util.spec_from_file_location("ioc_accord_for_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.dirname(path))
    spec.loader.exec_module(mod)
    return mod


if os.path.exists(PLUGIN_COPY):   # not in the bridge image, which has only bridge/
    check("the bridge and plugin copies are identical", filecmp.cmp(os.path.join(HERE, "..", "tracing", "turn_text.py"), PLUGIN_COPY, shallow=False))

# ---- ACCORD requests: the bridge's wire body, and the prompt an agent builds from it
GROUND = ('<accord-delivery state="39f5bd30" check="d4148e9b"></accord-delivery>\n\nGROUND_REQUEST\n\n'
          "Activate your `accord-receiver` skill and follow its GROUND_REQUEST handler.\n\n"
          'KEY_TERMS: [\n  "export weekly_ops_report",\n  "initial permission granted"\n]\n')
shown = T.request_text(GROUND)
check("ACCORD request: phase and ask", shown.startswith("ACCORD ground: define each key term"), shown)
check("ACCORD request: payload as a list", "- export weekly_ops_report" in shown and "- initial permission granted" in shown, shown)
check("ACCORD request: no plumbing", "accord-delivery" not in shown and "Activate your" not in shown, shown)
if os.path.exists(PLUGIN_COPY):   # the agents' prompt builder is not in the bridge image
    prompt = plugin_accord().build_prompt("sim_a", GROUND) + "\n\n" + MARKER
    check("ACCORD prompt (handlers first) reads the same as the request", T.request_text(prompt) == shown, T.request_text(prompt))
    check("SCOPE marker removed", "scope-session" not in T.request_text(prompt))
    cut = prompt[:3000]   # a prompt cut short before its request
    check("a prompt cut before its request is not mislabelled", not T.request_text(cut).startswith("ACCORD execution"),
          T.request_text(cut)[:120])
convene = ('CONVENE_REQUEST\n\nActivate your `accord-receiver` skill and follow its CONVENE_REQUEST handler.\n\n'
           'TASK: Moltbook topic: Is the export still authorized?\nScenario: the permission says &quot;export&quot;.\n\nCURRENT_FRAME: []\n')
shown = T.request_text(convene)
check("ACCORD convene: topic on one line, empty section dropped",
      "Topic: Moltbook topic: Is the export still authorized?" in shown and "Current frame" not in shown and "Scenario" not in shown, shown)

# ---- CONCORD prompts
ANCHOR = ("TASK: anchor\nRate two outcomes on your own raw 0-100 scale...\nx_reject: Exported without permission.\n"
          "x_ideal: Exported in full compliance.\n\nAnswer with this one JSON object...\n" + MARKER)
shown = T.request_text(ANCHOR)
check("CONCORD anchor", shown.splitlines()[0].startswith("CONCORD anchor:") and "Bad outcome: Exported without permission." in shown
      and "Ideal outcome: Exported in full compliance." in shown, shown)
SCORE = ("TASK: score seed-sim_a,seed-sim_b\nRate each candidate...\ncandidate format: a recommendation\n"
         "candidate seed-sim_a: Authorized.\n  its rationale: ...\ncandidate seed-sim_b: Unauthorized.\n")
shown = T.request_text(SCORE)
check("CONCORD score lists the candidates, not the format line",
      "- seed-sim_a: Authorized." in shown and "- seed-sim_b: Unauthorized." in shown and "format" not in shown, shown)
check("CONCORD repair found after a preamble",
      T.request_text("Apply your SOUL.md role strictly.\n\nTASK: repair\nPropose...").startswith("CONCORD repair:"))

# ---- replies
fenced = ('```\n<accord-delivery state="a1b2c3d4" check="9f2c71ab"></accord-delivery>\n\n'
          '{"agent": "sim_a", "roles": ["auditor"], "capabilities": ["read logs", "check grants"], "holdings_summary": "I audit."}\n```')
shown = T.reply_text(fenced)
check("ACCORD card reply", shown.startswith("Role: auditor") and "Can check: read logs, check grants" in shown
      and "What I hold: I audit." in shown and "sim_a" not in shown and "```" not in shown, shown)
check("anchor reply", T.reply_text('{"anchor": {"raw_reject": 10, "raw_ideal": 90}}')
      == "On my scale: bad outcome 10/100, ideal outcome 90/100.")
check("seed reply", T.reply_text('{"seed": {"candidate": "Deny.", "rationale": "Restricted."}}') == "Proposal: Deny.\nWhy: Restricted.")
shown = T.reply_text('{"scores": [{"id": "r1-sim_a", "raw": 90, "reasoning": "Fits."}, {"id": "r1-sim_b", "raw": 15}]}')
check("scores reply", shown == "Ratings:\n- r1-sim_a: 90/100 — Fits.\n- r1-sim_b: 15/100", shown)
check("a reply without JSON is kept as text", T.reply_text("I could not decide.") == "I could not decide.")

# ---- the bridge's own turns
BLOCK = ('<concord-delivery seq="1" state="14db6445"></concord-delivery>\n\n<concord-anchor>\n'
         "  <x_reject>Exported without permission.</x_reject>\n  <x_ideal>Exported in full compliance.</x_ideal>\n"
         "  <instructions>Rate both.</instructions>\n</concord-anchor>")
shown = T.concord_block_text(["sim_a", "sim_b"], BLOCK)
check("CONCORD request block", shown is not None and shown.startswith("To sim_a, sim_b:\nCONCORD anchor:")
      and "Bad outcome: Exported without permission." in shown, shown)
# CONCORD 0.2 asks for ratings by forwarding the candidates; scores and anchors are forwarded the same way
CANDIDATES = ('<concord-delivery seq="7" state="bb"></concord-delivery>\n\n'
              '<concord-candidate-reply id="seed-sim_a" agent="sim_a" state="bb" ack="6">\n'
              '  <candidate>Deny the export.</candidate>\n  <rationale>Restricted data.</rationale>\n</concord-candidate-reply>')
shown = T.concord_block_text(["sim_b", "sim_c"], CANDIDATES)
check("forwarded candidates are the score request", shown == "To sim_b, sim_c:\nCONCORD score: rate each candidate on your own "
      "0-100 scale.\n- seed-sim_a (by sim_a): Deny the export.\n  Why: Restricted data.", shown)
SCORES = ('<concord-delivery seq="12" state="bb"></concord-delivery>\n\n<concord-score-reply agent="sim_a" state="bb" ack="7">\n'
          '  <score candidate_id="seed-sim_a">\n    <raw>85.0</raw>\n    <reasoning>Fits.</reasoning>\n  </score>\n'
          '  <score candidate_id="seed-sim_b">\n    <raw>40</raw>\n  </score>\n</concord-score-reply>')
shown = T.concord_block_text(["sim_b"], SCORES)
check("forwarded ratings: every rating on one line, then the reasoning given", shown == "To sim_b:\nForwarded: sim_a rated "
      "seed-sim_a 85/100, seed-sim_b 40/100\n  seed-sim_a: Fits.", shown)
ANCHORS = ('<concord-delivery seq="2" state="bb"></concord-delivery>\n\n<concord-anchor-reply agent="sim_a" state="bb" ack="1">\n'
           '  <raw_reject>10.0</raw_reject>\n  <raw_ideal>90.0</raw_ideal>\n</concord-anchor-reply>')
check("forwarded anchors", T.concord_block_text(["sim_b"], ANCHORS)
      == "To sim_b:\nForwarded: sim_a put the bad outcome at 10/100 and the ideal at 90/100")
check("a block with nothing to show is not a turn",
      T.concord_block_text(["sim_b"], '<concord-delivery seq="2" state="bb"></concord-delivery>') is None)
report = {"outcome": "BEST_EFFORT", "winning_candidate": {"id": "r3-sim_a", "by": "sim_a", "candidate": "Deny the export."},
          "normalised_scores": {"sim_a": 1.0, "sim_b": 0.25, "sim_c": None}}
shown = T.concord_result_text(report, 0.6)
check("CONCORD result", "ended best effort" in shown and "r3-sim_a, proposed by sim_a): Deny the export." in shown
      and "sim_b 0.25" in shown and "sim_c no reply" in shown and "Below the bar: sim_b, sim_c" in shown, shown)
lock = {"status": "LOCKED", "locked_intent_contract": {
    "problem_frame": [{"id": "s1", "text": "The report changed.", "support": 4}],
    "glossary": [{"term": "export", "status": "flagged"}],
    "verifiable_objective": {"checks": [{"criterion": "Track versions.", "assigned_to": "sim_a"}], "uncovered": ["Re-grant rules"]},
    "flagged_items": ["ambiguous_term: export"]}}
shown = T.accord_lock_text(lock)
check("ACCORD lock summary", "- The report changed. (4)" in shown and "- export: flagged" in shown
      and "- Track versions. (sim_a)" in shown and "Knowledge no agent holds: Re-grant rules" in shown, shown)


def recorded_turn():
    """One bridge turn recorded through observability.record_turn: (input, output) as the span carries them.
    None when the Observe SDK is not installed (outside the bridge image)."""
    os.environ.update(OTLP_HTTP_ENDPOINT="http://127.0.0.1:9", OBSERVE_ENABLED="true", OBSERVE_TRACE_CONTENT="true",
                      OBSERVE_REALTIME_OBSERVABILITY_ENABLED="false")
    try:
        from tracing import observability as obs
        if not obs._ensure():
            return None
        from opentelemetry import trace
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    except ImportError:
        return None
    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    with obs.observe_session():
        obs.record_turn({"to": "sim_a", "request": "<wire>", "display": "To sim_a:\nACCORD frame: say it."}, "the last turn")
    turns = [dict(s.attributes) for s in exporter.get_finished_spans() if s.name.endswith(".agent")]
    return (turns[0].get("ioa_observe.entity.input"), turns[0].get("ioa_observe.entity.output")) if turns else ("", "")


seen = recorded_turn()
if seen is not None:
    check("a bridge turn's span input is the previous turn, as text", seen[0] == "the last turn", repr(seen[0]))
    check("a bridge turn's span output is its display text, not JSON", seen[1] == "To sim_a:\nACCORD frame: say it.", repr(seen[1]))

print(f"\n{'FAIL' if FAILS else 'ok'}: {len(FAILS)} failing" if FAILS else "\nok: plain-text turns")
sys.exit(1 if FAILS else 0)
