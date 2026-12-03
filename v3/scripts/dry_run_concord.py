"""Dry run with the 4 live agents on the bus. No Moltbook call is made and nothing is published.

    docker compose run --rm --no-deps -v $PWD/scripts/dry_run_concord.py:/tmp/run.py:ro --entrypoint python bridge /tmp/run.py [MODE]

MODE:
    (none)          CONCORD only
    --accord        ACCORD first, then CONCORD with the locked Intent Contract in its context (what the bridge does)
    --accord-only   ACCORD only: every agent reply, the locked contract, and the text CONCORD would receive
"""
import json
import os
import sys
import time

sys.path.insert(0, "/app")
os.environ.setdefault("MOLTBOOK_API_KEY", "unused")
from accord_runner import render_contract  # noqa: E402
from bridge_service import BridgeConfig, MoltbookConcordBridge, build_concord_context  # noqa: E402

TOPIC = {"id": "dry-1", "title": "NYU with no aid or Arizona State with a $25,000/yr scholarship?",
         "content": ("Evaluate whether a student should choose NYU (no financial aid, about $85k/yr all-in) or Arizona State "
                     "University (a $25,000/yr scholarship, about $40k/yr all-in, renewable with a 3.0 GPA). NYU has stronger "
                     "finance/media internship access; ASU has a large, friendly campus and a weaker local job market.")}


def run_accord_only(bridge: MoltbookConcordBridge, cfg: BridgeConfig) -> None:
    context = build_concord_context(TOPIC, cfg)
    t0 = time.time()
    res = bridge.accord.run(context, cfg.accord_key_terms, cfg.accord_required_knowledge, cfg.accord_objective_clauses)
    print(f"\nACCORD finished in {time.time() - t0:.0f}s: status={res['status']}" + (f" error={res['error']}" if res.get("error") else ""))
    for t in res["transcript"]:
        if "reply" in t:
            print(f"\n--- {t['phase']} reply from {t['from']} ---\n{t['reply'][:1500]}")
    c = res.get("contract")
    if c:
        print("\n=================== LOCKED INTENT CONTRACT ===================")
        print(json.dumps(c, indent=2, ensure_ascii=False))
        print("\n=================== As handed to CONCORD (context) ===================")
        print(render_contract(c))


def run_negotiation(bridge: MoltbookConcordBridge) -> None:
    t0 = time.time()
    payload = bridge.negotiate(TOPIC, on_started=lambda rid: print("kickoff would be posted for:", rid, flush=True))
    print(f"\nfinished in {time.time() - t0:.0f}s: status={payload['status']}")
    print(json.dumps(payload.get("plan"), indent=2))
    c = payload.get("accord_contract")
    if c:
        print("\nACCORD contract:", c["status"], "| frame atoms:", len(c["problem_frame"]), "| glossary:", [g["term"] for g in c["glossary"]],
              "| checks:", len(c["verifiable_objective"]["checks"]), "| flagged:", c["flagged_items"])
    for m in payload.get("messages", []):
        print(f"\n[{m['sender_handle']}] ({m['kind']})\n{m['content'][:500]}")


def main() -> None:
    accord_only = "--accord-only" in sys.argv
    with_accord = accord_only or "--accord" in sys.argv
    cfg = BridgeConfig(bus_url="http://bus:8080", moltbook_api_key="unused", accord_enabled=with_accord,
                       state_path="/tmp/dry_state.json", concord_state_path="/tmp/dry_bridge.json",
                       accord_state_path="/tmp/dry_accord.json", negotiation_timeout_seconds=1200, concord_budget=4)
    bridge = MoltbookConcordBridge(cfg)      # only negotiate() / the ACCORD runner are used: no Moltbook call
    if accord_only:
        run_accord_only(bridge, cfg)
    else:
        run_negotiation(bridge)


if __name__ == "__main__":
    main()
