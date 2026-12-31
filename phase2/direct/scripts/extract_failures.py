"""Step 4: wait until SCOPE has analysed a session, then save all its cognitive failures, read from SCOPE's API. Free.

  uv run scripts/extract_failures.py <application>_<session id>              the name ingest_thread.py prints
  uv run scripts/extract_failures.py <application>_<session id> --no-wait    a session SCOPE analysed long ago

Writes cognitive_failures/<application>_<session id>.json: the totals, the counts by code, every failure with its agent
and turn, and, when known, the post's id and the model SCOPE used.
"""
import argparse
import json
import os
import re
from collections import Counter

import common


def export(app, session):
    """All failures SCOPE has stored for a session. Refuses a session of another application."""
    from simulator.personas.persona_service import scope_failures
    from tracing.scope_trigger import api_fetcher
    failures = scope_failures(session)   # also checks the form of the id
    if api_fetcher(os.environ["SCOPE_API_URL"], app, session)() is None:
        raise ValueError(f"session {session} is not in SCOPE's application {app!r}")
    by_code = {}
    for f in failures:
        by_code.setdefault(f["code"], Counter())[f["confidence"]] += 1
    return {"application": app, "session": session, "total": len(failures),
            "by_confidence": Counter(f["confidence"] for f in failures), "by_code": by_code, "failures": failures}


def post_of(name):
    """The Moltbook post of a session that was sent from here: it is in the copy of its spans in traces/."""
    spans = common.DIRECT / "traces" / name / "bridge.jsonl"
    m = spans.is_file() and re.search(r'"moltbook\.post\.id",\s*"value":\s*\{"stringValue":\s*"([^"]+)"', spans.read_text(encoding="utf-8"))
    return m[1] if m else None


def extract(name, wait=True, timeout=2400):
    """Returns the file it wrote."""
    from tracing import scope_trigger as trigger
    app, _, session = name.rpartition("_")
    if not app:
        raise ValueError(f"not a session name (<application>_<session id>): {name}")
    common.scope_ready(sending=False)
    if wait:
        print(f"Waiting for SCOPE's analysis of {name} (up to {timeout // 60} minutes)", flush=True)
        status, result = trigger.await_verdict(session, trigger.docker_log_reader(trigger.find_worker_containers()),
                                               trigger.api_fetcher(os.environ["SCOPE_API_URL"], app, session), timeout, 15)
        if status != "done":
            reason = result if status == "error" else "SCOPE has not finished it, or its log no longer says so"
            raise RuntimeError(f"no failures saved: {reason}. Try again: uv run scripts/extract_failures.py {name}   "
                               "(--no-wait if SCOPE analysed it long ago)")
    else:
        print("Not checked whether SCOPE has finished this session: 0 failures can also mean that it has not.")
    # For the web page. The model is only sure when SCOPE's log still has the session: its settings may have changed since an old one.
    found = {"post_id": post_of(name), "model": wait and os.getenv("SCOPE_MODEL") or None, **export(app, session)}
    out = common.DIRECT / "cognitive_failures" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(found, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{found['total']} failures {dict(found['by_confidence'])}: {out.relative_to(common.DIRECT)}")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("session", help="<application>_<session id>")
    ap.add_argument("--no-wait", action="store_true")
    a = ap.parse_args()
    common.load_env()
    extract(a.session, wait=not a.no_wait)


if __name__ == "__main__":
    common.run(main)
