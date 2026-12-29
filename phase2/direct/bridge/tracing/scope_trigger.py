#!/usr/bin/env python3
"""
Wait for SCOPE's cognitive-failure analysis of one session, then decide whether the persona step should run.

SCOPE sends no signal when its analysis is done, and when it finds nothing it writes nothing, so "still working"
and "found nothing" look the same through its API. Its failure worker does log one line per session when it has
finished, so this waits for that line in the worker's container log, then reads the failures from SCOPE's API
(whose cache can lag the worker by a few minutes). Two SCOPE versions are understood:

* the pinned one (SCOPE_REF): the symbolic extractor (in the `ingestion` service) turns the session into goals,
  tasks, claims and facts, then the rule-based `failure-detection` worker logs
  "Session <id>: N finding(s), M report(s) written";
* older ones: the LLM-judge `cognitive-failure` worker logs "Session <id>: N failure(s) detected, ...".

A session the extractor failed on, or got nothing out of, is an error, not "no failure": SCOPE never judged it.

The trigger fires when SCOPE found at least one multi-agent failure (a dyadic D* or collective C* code): those
are in scope for the test plan; individual failures (I*) are recorded but never trigger. The verdict is written
to scope_triggers/<session>.json, with the agents whose personas the next step needs.

    python bridge/tracing/scope_trigger.py --session <id> [--app moltbook-posts] [--post <post_id>]

Runs on the host, standard library only: it needs `docker` (for the worker's log) and SCOPE's gateway
(SCOPE_API_URL, default http://localhost:8080). Exit 0: triggered; 3: done, no multi-agent failure;
1: timed out or SCOPE could not analyse the session.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

# SCOPE's failure taxonomy (backend/workers/cognitive-failure-worker/.../data/failures.json in the SCOPE checkout).
# Its API reports a failure by name, or by code when a detection has no name.
CODE_BY_NAME = {
    "Individual Representational Failure": "IR-1",
    "Semantic and Ontological Misalignment": "DR-1",
    "Representational Fidelity Loss at Interface": "DR-2",
    "Shared Task Model Failure": "CR-1",
    "Shared State Degradation": "CR-2",
    "Intention Stability Failure": "IC-1",
    "Plan Revision Failure": "IC-2",
    "Communication Policy Inefficiency": "DC-1",
    "Illocutionary Misidentification": "DC-2",
    "Negotiation and Consensus Failure": "DC-3",
    "Task Delegation Failure": "DC-4",
    "Task Decomposition and Role Allocation Failure": "CC-1",
    "Collective Goal Coordination Failure": "CC-2",
    "Incomplete Synthesis": "CC-3",
    "Situational State Synchronisation Failure": "CC-4",
    "Individual Metacognitive Blindness": "IE-1",
    "Peer Knowledge Modeling Failure": "DE-1",
    "Verification and Epistemic Control Failure": "CE-1",
    "Collective Reasoning Degradation": "CS-1",
    "Unformalized Coordination Commitments": "CS-2",
}
_CODE = re.compile(r"^[IDC][RCES]-\d$", re.I)
BRIDGE_AGENTS = {"moltbook_bridge"}   # the bridge's own spans, not a Moltbook agent

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def failure_code(name: str) -> str:
    """The taxonomy code for a failure SCOPE reports by name or code; an unknown name is returned unchanged."""
    name = str(name or "").strip()
    if _CODE.match(name):
        return name.upper()
    return CODE_BY_NAME.get(name, name)


def is_multi_agent(code: str) -> bool:
    """Dyadic (D*) and collective (C*) failures are between agents; individual (I*) ones are not."""
    return bool(_CODE.match(code)) and code[0].upper() in "DC"


def bare_session_id(session_id: str, app: Optional[str] = None) -> str:
    """The SDK names a session `<app>_<uuid>` (what scope_ingest.py prints); SCOPE's worker log and API use the
    uuid alone. Strips the app prefix when given, else anything before the last underscore of an `x_<uuid>`."""
    sid = str(session_id or "").strip()
    if app and sid.startswith(app + "_"):
        return sid[len(app) + 1:]
    m = re.match(r"^.+_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", sid, re.I)
    return m.group(1) if m else sid


def worker_verdict(log_text: str, session_id: str) -> Optional[Tuple[str, Any]]:
    """What SCOPE's worker logs say about a session: ("done", n_failures written), ("error", reason),
    or None while it has not finished it. Reads the lines of both SCOPE versions (see the module docstring)."""
    sid = re.escape(session_id)
    text = _ANSI.sub("", log_text or "")
    found = None
    for line in text.splitlines():
        m = (re.search(rf"Session {sid}: \d+ finding\(s\), (\d+) report\(s\) written", line)   # failure-detection
             or re.search(rf"Session {sid}: (\d+) failure\(s\) detected", line))               # cognitive-failure
        if m:
            found = ("done", int(m.group(1)))
        elif re.search(rf"Session {sid} has no trajectory steps", line):
            found = ("error", "SCOPE has no trajectory for this session: nothing to analyse")
        elif re.search(rf"Session {sid} has no symbolic state in the KG", line):
            found = ("error", "SCOPE's symbolic extractor wrote nothing for this session: nothing to analyse")
        elif re.search(rf"Session {sid} has no claim, fact, goal or task", line):
            found = ("error", "SCOPE extracted no claim, fact, goal or task from this session: nothing to analyse")
        elif re.search(rf"Extraction failed for session_id={sid}", line):
            found = ("error", "SCOPE's symbolic extraction failed (see the ingestion container's log)")
        elif re.search(rf"Failure detection failed for session_id={sid}", line):
            found = ("error", "SCOPE's failure detection failed (see the failure-detection container's log)")
        else:
            m = re.search(rf"detection failed for session {sid}: (.*)", line)
            if m:
                found = ("error", "SCOPE's failure detection failed: " + m.group(1).strip())
    return found   # the last line wins: a re-run of the session overwrites its detections


def decide(session: Dict[str, Any], post_id: Optional[str] = None,
           codes: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """The trigger verdict for one session of SCOPE's sessions-with-cognitive-observability response.
    `codes` narrows the failures that trigger (default: every multi-agent code)."""
    wanted = {c.upper() for c in codes} if codes else None
    hits, others = [], []
    for f in session.get("cognitiveFailures") or []:
        code = failure_code(f.get("name", ""))
        item = {"code": code, "name": f.get("name", ""), "confidence": f.get("confidence", ""),
                "reasoning": f.get("reasoning", "")}
        in_scope = is_multi_agent(code) and (wanted is None or code in wanted)
        (hits if in_scope else others).append(item)
    agents = sorted(a for a in session.get("agents") or [] if a not in BRIDGE_AGENTS)
    return {
        "trigger": bool(hits),
        "post_id": post_id,
        "session_id": session.get("sessionId"),
        "failures": hits,
        "out_of_scope": others,
        "agents": agents,
    }


def await_verdict(session_id: str, read_log: Callable[[], str], fetch: Callable[[], Optional[Dict[str, Any]]],
                  timeout: float = 1200, interval: float = 30,
                  now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
    """Wait until the worker has finished the session and the API shows what it found.
    Returns ("done", session), ("error", reason) or ("timeout", last session seen or None)."""
    deadline = now() + timeout
    session = None
    while True:
        verdict = worker_verdict(read_log(), session_id)
        if verdict and verdict[0] == "error":
            return "error", verdict[1]
        if verdict:
            session = fetch()
            # SCOPE's API lists one failure per code (several reports of one code are merged), so it can show
            # fewer failures than the worker wrote: wait only until it shows some when the worker wrote some.
            if session is not None and len(session.get("cognitiveFailures") or []) >= min(verdict[1], 1):
                return "done", session
        if now() >= deadline:
            return "timeout", session
        sleep(interval)


# --- talking to docker and SCOPE ---

# The compose services whose logs say when a session is done: the failure worker of either SCOPE version, and
# `ingestion`, where the pinned SCOPE's symbolic extractor logs a failed extraction.
FAILURE_SERVICES = ("failure-detection", "cognitive-failure")
EXTRACTOR_SERVICE = "ingestion"


def _containers(service: str) -> list:
    return subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.service={service}",
                           "--format", "{{.Names}}"], capture_output=True, text=True, check=True).stdout.split()


def find_worker_containers() -> list:
    """The running containers whose logs the trigger reads: SCOPE's failure worker (`failure-detection` in the
    pinned SCOPE, `cognitive-failure` in older ones) and, when there is one, the `ingestion` service."""
    workers = [c for svc in FAILURE_SERVICES for c in _containers(svc)[:1]]
    if not workers:
        raise RuntimeError("SCOPE's failure worker is not running: docker ps shows no "
                           + " or ".join(FAILURE_SERVICES) + " container")
    return workers + _containers(EXTRACTOR_SERVICE)[:1]


def docker_log_reader(containers, since: Optional[str] = None) -> Callable[[], str]:
    if isinstance(containers, str):
        containers = [containers]

    def read() -> str:
        out = []
        for container in containers:
            cmd = ["docker", "logs", container] + (["--since", since] if since else [])
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            out.append((res.stdout or "") + (res.stderr or ""))   # the workers log to stderr
        return "\n".join(out)
    return read


def api_fetcher(api_url: str, app: str, session_id: str) -> Callable[[], Optional[Dict[str, Any]]]:
    url = (f"{api_url.rstrip('/')}/api/v1/applications/{urllib.parse.quote(app, safe='')}"
           f"/sessions-with-cognitive-observability?session_id={urllib.parse.quote(session_id)}")

    def fetch() -> Optional[Dict[str, Any]]:
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                data = json.load(resp)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"   SCOPE API not answering yet ({exc}); retrying", file=sys.stderr)
            return None
        for s in data.get("sessions") or []:
            if s.get("sessionId") == session_id:
                return s
        return None
    return fetch


def _main(argv) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--session", required=True, help="SCOPE session id (scope_ingest.py prints it)")
    ap.add_argument("--app", default=os.getenv("OBSERVE_APP_NAME", "moltbook-posts"), help="SCOPE application name")
    ap.add_argument("--post", help="the Moltbook post id, recorded in the verdict")
    ap.add_argument("--api", default=os.getenv("SCOPE_API_URL", "http://localhost:8080"), help="SCOPE's gateway")
    ap.add_argument("--codes", help="comma-separated failure codes that trigger (default: every multi-agent code)")
    ap.add_argument("--timeout", type=float, default=1200, help="seconds to wait for the analysis (default 1200)")
    ap.add_argument("--interval", type=float, default=30, help="seconds between checks (default 30)")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scope_triggers"),
                    help="folder for the verdict JSON (default: scope_triggers/ in the direct stack)")
    args = ap.parse_args(argv)

    args.session = bare_session_id(args.session, args.app)
    containers = find_worker_containers()
    print(f"Waiting for SCOPE's failure analysis of session {args.session} (logs of {', '.join(containers)}, "
          f"up to {int(args.timeout)} s)...")
    status, result = await_verdict(args.session, docker_log_reader(containers),
                                   api_fetcher(args.api, args.app, args.session),
                                   timeout=args.timeout, interval=args.interval)
    if status == "error":
        print(f"!! {result}", file=sys.stderr)
        return 1
    if status == "timeout":
        print(f"!! SCOPE had not finished session {args.session} after {int(args.timeout)} s", file=sys.stderr)
        return 1

    codes = [c.strip() for c in args.codes.split(",") if c.strip()] if args.codes else None
    verdict = decide(result, post_id=args.post, codes=codes)
    verdict["app"] = args.app
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, f"{args.session}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(verdict, fh, indent=2)

    for f in verdict["failures"]:
        print(f"   {f['code']} {f['name']} ({f['confidence']})")
    for f in verdict["out_of_scope"]:
        print(f"   ({f['code']} {f['name']}: not multi-agent, ignored)")
    if verdict["trigger"]:
        print(f"TRIGGER: {len(verdict['failures'])} multi-agent failure(s). Personas needed for: "
              f"{', '.join(verdict['agents'])}")
    else:
        print("No multi-agent failure: the persona step does not run.")
    print(f"Verdict: {os.path.normpath(path)}")
    return 0 if verdict["trigger"] else 3


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
