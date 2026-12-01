"""Check inside a Hermes agent container that its live config.yaml suits Mycelium negotiations:

  1. A stuck loop inside ONE turn (the same `mycelium respond` call again and again)
     is stopped quickly, so the next wake (queued by busy_input_mode: queue) gets through.
  2. A full negotiation of ROUNDS turns, each its own wake, is never halted.

    docker exec -i hermes_spoke_studentlife /opt/hermes/.venv/bin/python - < hermes/tests/check_guardrail.py

Exit 0 = both hold."""
import sys

sys.path.insert(0, "/opt/hermes")
from ruamel.yaml import YAML  # noqa: E402  (Hermes ships ruamel, not PyYAML)
from agent.tool_guardrails import ToolCallGuardrailConfig, ToolCallGuardrailController  # noqa: E402

ROUNDS = 20         # a generous round budget for one concord negotiation
MAX_LOOP_CALLS = 8  # a looping turn must be stopped within this many identical calls

cfg = YAML(typ="safe").load(open("/opt/data/config.yaml"))
mode = (cfg.get("display") or {}).get("busy_input_mode", "interrupt")
conf = ToolCallGuardrailConfig.from_mapping(cfg.get("tool_loop_guardrails"), platform="mycelium-room")
args = {"command": "mycelium respond --room r --handle studentlife --task work/x --body accept"}
out = '{"output": "{\\"room\\": \\"r\\", \\"handle\\": \\"studentlife\\", \\"message_id\\": \\"m1\\"}", "exit_code": 0, "error": null}'


def call(ctl, i):
    decisions = [ctl.before_call("terminal", args), ctl.after_call("terminal", args, out, failed=False)]
    ctl.observe_call("terminal", args, out, tool_call_id=f"call_{i}")
    decisions.append(ctl.halt_decision)
    return any(d is not None and d.action in ("block", "halt") for d in decisions)


print(f"busy_input_mode={mode} hard_stop={conf.hard_stop_enabled} "
      f"identical-call limit={conf.no_progress_block_after}")
ok = True

ctl = ToolCallGuardrailController(conf)
ctl.reset_for_turn()
stopped_at = next((i for i in range(1, 50) if call(ctl, i)), None)
if stopped_at is not None and stopped_at <= MAX_LOOP_CALLS:
    print(f"PASS: a looping turn is stopped at identical call #{stopped_at}")
else:
    ok = False
    print(f"FAIL: a looping turn is stopped at call {stopped_at} (want <= {MAX_LOOP_CALLS})")

halted = False
for r in range(ROUNDS):
    ctl = ToolCallGuardrailController(conf)  # each round is a new turn
    ctl.reset_for_turn()
    halted = halted or call(ctl, r)
if not halted:
    print(f"PASS: {ROUNDS} rounds, one turn each, are never halted")
else:
    ok = False
    print(f"FAIL: a normal {ROUNDS}-round negotiation was halted")

if mode != "queue":
    ok = False
    print("FAIL: display.busy_input_mode is not 'queue' (round messages can be dropped)")
sys.exit(0 if ok else 1)
