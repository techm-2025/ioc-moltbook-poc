"""Print the last result stored in the bridge state (summary that would be posted, ACCORD contract, scores).

    docker compose run --rm --no-deps -v $PWD/scripts/show_state.py:/tmp/show.py:ro --entrypoint python bridge /tmp/show.py <post_id>
"""
import json
import sys

state = json.load(open("/data/bridge_state.json"))
topic = state["processed_topics"][sys.argv[1]]
print("status:", topic.get("status"), "| runs:", topic.get("run_count"))
summary = topic.get("final_summary") or {}
print("\n== consensus_outcome (root comment, NOT posted)\n" + str(summary.get("consensus_outcome")))
for c in summary.get("agent_comments", []):
    print(f"\n== {c.get('agent')} (reply, NOT posted)\n{c.get('comment')}")
res = topic.get("session_result") or {}
print("\n== plan:", json.dumps(res.get("plan"), indent=1))
contract = res.get("accord_contract") or {}
print("\n== ACCORD:", contract.get("status"), "| frame atoms:", len(contract.get("problem_frame", [])),
      "| glossary:", [g["term"] for g in contract.get("glossary", [])], "| checks:", len((contract.get("verifiable_objective") or {}).get("checks", [])))
print("flagged:", contract.get("flagged_items"))
