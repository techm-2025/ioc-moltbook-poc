#!/usr/bin/env python3
"""Offline test of the SCOPE trigger (bridge/scope_trigger.py): when SCOPE's failure analysis of a session is done,
and whether it found a multi-agent failure that should start the persona step. Standard library only:

    python bridge/tests/test_scope_trigger.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import scope_trigger as st  # noqa: E402

FAILS = []
SID = "d5dd9b97-8482-4c8f-85f7-e7c0e1f52724"
OTHER = "8c272146-dc05-4cc7-a475-23d0ea88453b"


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


# --- failure names and codes ---
check("code from SCOPE's name", st.failure_code("Verification and Epistemic Control Failure") == "CE-1")
check("code from a code", st.failure_code("dc-3") == "DC-3")
check("unknown name kept as is", st.failure_code("Something New") == "Something New")
check("multi-agent codes are the dyadic and collective ones",
      st.is_multi_agent("CE-1") and st.is_multi_agent("DR-2") and not st.is_multi_agent("IE-1"))

# --- session ids as the SDK prints them ---
check("app prefix stripped", st.bare_session_id(f"moltbook-corpus_{SID}", "moltbook-corpus") == SID)
check("prefix stripped without the app name", st.bare_session_id(f"some_app_{SID}") == SID)
check("bare id unchanged", st.bare_session_id(SID) == SID)

# --- the worker's log says when a session is done ---
LOG = (
    "\x1b[90m2026-12-19 19:24:16,477 - cognitive_failure_worker.worker - INFO - CognitiveFailureWorker: checking session "
    f"{SID}\n"
    f"2026-12-19 19:24:53,099 - cognitive_failure_worker.worker - INFO - Session {SID}: 0 failure(s) detected, "
    "0 written | turns=15 tokens=366249\n"
    f"2026-12-19 20:09:16,896 - cognitive_failure_worker.worker - INFO - Session {OTHER}: 2 failure(s) detected, "
    "2 written | turns=6 tokens=43710\n"
)
check("done with 0 failures", st.worker_verdict(LOG, SID) == ("done", 0), st.worker_verdict(LOG, SID))
check("done with 2 failures", st.worker_verdict(LOG, OTHER) == ("done", 2), st.worker_verdict(LOG, OTHER))
check("not seen yet", st.worker_verdict(LOG, "11111111-0000-0000-0000-000000000000") is None)
check("only checking so far", st.worker_verdict(LOG.splitlines()[0], SID) is None)
EMPTY = f"WARNING - Session {SID} has no trajectory steps: nothing to detect\n"
check("no trajectory is final", st.worker_verdict(EMPTY, SID)[0] == "error", st.worker_verdict(EMPTY, SID))
BROKEN = f"ERROR - Cognitive failure detection failed for session {SID}: timeout\n"
check("detection error is final", st.worker_verdict(BROKEN, SID)[0] == "error", st.worker_verdict(BROKEN, SID))

# --- the decision ---
SESSION = {
    "sessionId": OTHER,
    "agents": ["moltbook_bridge", "orionzion", "federgeist"],
    "cognitiveFailures": [
        {"name": "Individual Metacognitive Blindness", "confidence": "medium", "reasoning": "r1"},
        {"name": "Verification and Epistemic Control Failure", "confidence": "high", "reasoning": "r2"},
    ],
}
d = st.decide(SESSION, post_id="p1")
check("triggers on a multi-agent failure", d["trigger"] is True, d)
check("in-scope failures carry their codes", [f["code"] for f in d["failures"]] == ["CE-1"], d["failures"])
check("individual failures kept apart", [f["code"] for f in d["out_of_scope"]] == ["IE-1"], d["out_of_scope"])
check("agents for the persona step leave out the bridge", d["agents"] == ["federgeist", "orionzion"], d["agents"])
check("post id recorded", d["post_id"] == "p1")

only_individual = dict(SESSION, cognitiveFailures=SESSION["cognitiveFailures"][:1])
check("no trigger on individual failures only", st.decide(only_individual)["trigger"] is False)
check("no trigger without failures", st.decide(dict(SESSION, cognitiveFailures=[]))["trigger"] is False)
narrow = st.decide(SESSION, codes={"DC-3"})
check("a narrower code list is honoured", narrow["trigger"] is False and narrow["out_of_scope"], narrow)

# --- waiting: worker done, then the API catches up (its cache can lag by up to a minute) ---
class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run(logs, sessions, timeout=600):
    clock = Clock()
    logs, sessions = iter(logs), iter(sessions)
    last = {"log": "", "session": None}

    def read_log():
        last["log"] = next(logs, last["log"])
        return last["log"]

    def fetch():
        last["session"] = next(sessions, last["session"])
        return last["session"]

    return st.await_verdict(SID, read_log, fetch, timeout=timeout, interval=30, now=clock.now, sleep=clock.sleep), clock


done2 = f"Session {SID}: 2 failure(s) detected, 2 written | turns=1 tokens=1\n"
with_fail = dict(SESSION, sessionId=SID)
stale = dict(with_fail, cognitiveFailures=[])
(status, session), clock = run(["", "", done2], [stale, stale, stale, with_fail])
check("waits for the worker, then for the API", status == "done" and session is with_fail, (status, session))

(status, session), _ = run([f"Session {SID}: 0 failure(s) detected, 0 written\n"], [stale])
check("finished with nothing found", status == "done" and session is stale, (status, session))

(status, _), clock = run([""], [None], timeout=120)
check("gives up at the timeout", status == "timeout" and clock.t >= 120, (status, clock.t))

(status, _), _ = run([EMPTY], [None])
check("stops on a worker error", status == "error", status)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    sys.exit(1)
print("all passed")
