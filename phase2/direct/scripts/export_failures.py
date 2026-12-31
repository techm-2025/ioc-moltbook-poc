#!/usr/bin/env python3
"""Write all cognitive failures SCOPE found in one session to a JSON file. Only reads SCOPE, no model call.

  SCOPE_API_URL=http://localhost:8088 python3 scripts/export_failures.py APP_NAME SESSION_ID [OUT.json]

OUT.json defaults to <SESSION_ID>-failures.json in the current folder. Needs `requests`. SCOPE must have finished analysing the session.
"""
import json
import os
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from personas.persona_service import DEFAULT_SCOPE_URL, scope_failures  # noqa: E402


def export(app: str, session_id: str) -> dict:
    failures = scope_failures(session_id)   # also checks the form of the id
    api = (os.getenv("SCOPE_API_URL") or DEFAULT_SCOPE_URL).rstrip("/") + "/api/v1"
    http = requests.Session()
    http.trust_env = False
    resp = http.get(f"{api}/applications/{quote(app, safe='')}/sessions-with-cognitive-observability",
                    params={"session_id": session_id}, timeout=60)
    resp.raise_for_status()
    if session_id not in [s["sessionId"] for s in resp.json()["sessions"]]:
        raise ValueError(f"session {session_id} is not in SCOPE's application {app!r}")
    by_code = {}
    for f in failures:
        by_code.setdefault(f["code"], Counter())[f["confidence"]] += 1
    return {"application": app, "session": session_id, "total": len(failures),
            "by_confidence": Counter(f["confidence"] for f in failures), "by_code": by_code, "failures": failures}


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    try:
        result = export(sys.argv[1], sys.argv[2])
    except (ValueError, requests.RequestException) as exc:
        sys.exit(f"nothing written: {exc}")
    out = Path(sys.argv[3] if len(sys.argv) == 4 else f"{sys.argv[2]}-failures.json")
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{out}: {result['total']} failures, {dict(result['by_confidence'])}")
