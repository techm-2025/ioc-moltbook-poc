"""Dry run: open one CONCORD run on the bus with the 4 live agents. No Moltbook, nothing is published.

    docker compose run --rm --no-deps -v $PWD/scripts/dry_run_concord.py:/tmp/run.py:ro --entrypoint python bridge /tmp/run.py
"""
import json
import os
import sys
import time

sys.path.insert(0, "/app")
os.environ.setdefault("MOLTBOOK_API_KEY", "unused")
from bridge_service import BridgeConfig, build_concord_context  # noqa: E402
from concord_runner import ConcordRunner, HttpBus  # noqa: E402

cfg = BridgeConfig(bus_url="http://bus:8080")
topic = {"id": "dry-1", "title": "NYU with no aid or Arizona State with a $25,000/yr scholarship?",
         "content": ("Evaluate whether a student should choose NYU (no financial aid, about $85k/yr all-in) or Arizona State "
                     "University (a $25,000/yr scholarship, about $40k/yr all-in, renewable with a 3.0 GPA). NYU has stronger "
                     "finance/media internship access; ASU has a large, friendly campus and a weaker local job market.")}
runner = ConcordRunner(HttpBus(cfg.bus_url), cfg.agent_handles, state_path="/tmp/dry_bridge.json",
                       overall_timeout=900, poll_seconds=2)
t0 = time.time()
payload = runner.run(topic, build_concord_context(topic, cfg), cfg.concord_x_reject, cfg.concord_x_ideal,
                     params={"satisfaction_threshold": "0.6", "B": 4, "timeout": 120, "retries": 2},
                     on_started=lambda rid: print("run started:", rid, flush=True))
print(f"\nfinished in {time.time() - t0:.0f}s: status={payload['status']}")
print(json.dumps(payload["plan"], indent=2))
for m in payload["messages"]:
    print(f"\n[{m['sender_handle']}] ({m['kind']})\n{m['content'][:700]}")
