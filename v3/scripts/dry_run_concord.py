"""Dry run: open one CONCORD run on the bus with the 4 live agents. No Moltbook, nothing is published.

    docker compose run --rm --no-deps -v $PWD/scripts/dry_run_concord.py:/tmp/run.py:ro --entrypoint python bridge /tmp/run.py [--accord]
"""
import json
import os
import sys
import time

sys.path.insert(0, "/app")
os.environ.setdefault("MOLTBOOK_API_KEY", "unused")
from bridge_service import BridgeConfig, MoltbookConcordBridge  # noqa: E402

accord = "--accord" in sys.argv
cfg = BridgeConfig(bus_url="http://bus:8080", moltbook_api_key="unused", accord_enabled=accord, state_path="/tmp/dry_state.json",
                   concord_state_path="/tmp/dry_bridge.json", accord_state_path="/tmp/dry_accord.json", negotiation_timeout_seconds=1200,
                   concord_budget=4)
bridge = MoltbookConcordBridge(cfg)          # no Moltbook call is made: only negotiate() is used
topic = {"id": "dry-1", "title": "NYU with no aid or Arizona State with a $25,000/yr scholarship?",
         "content": ("Evaluate whether a student should choose NYU (no financial aid, about $85k/yr all-in) or Arizona State "
                     "University (a $25,000/yr scholarship, about $40k/yr all-in, renewable with a 3.0 GPA). NYU has stronger "
                     "finance/media internship access; ASU has a large, friendly campus and a weaker local job market.")}
t0 = time.time()
payload = bridge.negotiate(topic, on_started=lambda rid: print("kickoff would be posted for:", rid, flush=True))
print(f"\nfinished in {time.time() - t0:.0f}s: status={payload['status']}")
print(json.dumps(payload.get("plan"), indent=2))
if payload.get("accord_contract"):
    c = payload["accord_contract"]
    print("\nACCORD contract:", c["status"], "| frame atoms:", len(c["problem_frame"]), "| glossary:", [g["term"] for g in c["glossary"]],
          "| checks:", len(c["verifiable_objective"]["checks"]), "| flagged:", c["flagged_items"])
for m in payload.get("messages", []):
    print(f"\n[{m['sender_handle']}] ({m['kind']})\n{m['content'][:500]}")
