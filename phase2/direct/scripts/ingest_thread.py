"""Step 3: send a thread, a JSON file, to the running SCOPE as a new session. SCOPE then analyses it, which is PAID.

  uv run scripts/ingest_thread.py bridge/simulator/threads/015.json              prints the session's name
  uv run scripts/ingest_thread.py bridge/simulator/threads/015.json --extract    then waits and saves the failures too
  uv run scripts/ingest_thread.py bridge/simulator/threads/015.json --dry-run    shows the thread, sends nothing; free

The file is an original thread ({"post", "comments"}, or a ta_fail_ file of phase2/scope_integration) or the conversation.json of a
live run, which is sent with what each agent had read, from the bus.json next to it. Moltbook is not contacted.
"""
import argparse
import json
from pathlib import Path

import common


def ingest(file, app=None, dry_run=False):
    """Returns the session's name, <application>_<session id>."""
    from tracing import scope_ingest
    file = Path(file)
    data = json.loads(file.read_text(encoding="utf-8"))
    post, comments = scope_ingest.read_thread(data)
    if dry_run:
        scope_ingest._show(post, comments, scope_ingest.comment_inputs(post, comments), "")
        return None
    common.scope_ready()
    bus = file.with_name("bus.json")
    if file.name == "conversation.json" and bus.is_file():
        import conversation
        app = app or "moltbook-skills"
        session = conversation.send(json.loads(bus.read_text(encoding="utf-8")), data["post"], app)
    else:
        app = app or "moltbook-original"
        session = scope_ingest.ingest_moltbook_post(post, comments, app_name=app)
    if not session:
        raise RuntimeError("SCOPE tracing is off, nothing sent; look at OBSERVE_ENABLED and OTLP_HTTP_ENDPOINT in .env")
    name = session if session.startswith(app + "_") else f"{app}_{session}"
    print(f"SCOPE session: {name}", flush=True)
    return name


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("thread")
    ap.add_argument("--app", type=common.app_name, help="SCOPE application (default moltbook-original; a live run: moltbook-skills)")
    ap.add_argument("--extract", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not a.dry_run:
        common.load_env()
    name = ingest(a.thread, a.app, a.dry_run)
    if name and a.extract:
        from extract_failures import extract
        extract(name)
    elif name:
        print(f"Get its failures: uv run scripts/extract_failures.py {name}")


if __name__ == "__main__":
    common.run(main)
