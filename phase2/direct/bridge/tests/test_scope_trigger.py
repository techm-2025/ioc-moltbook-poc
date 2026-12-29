#!/usr/bin/env python3
"""Offline test of the SCOPE trigger (bridge/tracing/scope_trigger.py): when SCOPE's failure analysis of a session is done,
and whether it found a multi-agent failure that should start the persona step. Standard library only:

    python bridge/tests/test_scope_trigger.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from tracing import scope_trigger as st  # noqa: E402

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

# --- the pinned SCOPE: symbolic extractor (ingestion) then the rule-based failure-detection worker ---
# Lines as SCOPE a116325 logs them (session ad88b0d2 of the ta_fail_012 run, ids swapped).
PINNED = (
    f"\x1b[90m2026-12-21 17:16:14,833 - symbolic_extractor_worker.worker - INFO - SymbolicExtractorWorker: "
    f"extracting session {SID}\n"
    f"2026-12-21 17:17:13,791 - symbolic_extractor_worker.worker - INFO - Session {SID}: 21 nodes (Goal 1, Task 20); "
    "159 edges; 21 links outside the ontology left out\n"
    f"2026-12-21 17:17:13,802 - failure_detection_worker.worker - INFO - FailureDetectionWorker: checking session {SID}\n"
)
check("pinned: extracting and checking is not done", st.worker_verdict(PINNED, SID) is None, st.worker_verdict(PINNED, SID))
DONE7 = PINNED + (f"2026-12-21 17:17:16,802 - failure_detection_worker.worker - INFO - Session {SID}: "
                  "7 finding(s), 7 report(s) written\n")
check("pinned: done counts the reports written", st.worker_verdict(DONE7, SID) == ("done", 7), st.worker_verdict(DONE7, SID))
FILTERED = f"INFO - Session {SID}: 5 finding(s), 2 report(s) written\n"
check("pinned: reports, not findings", st.worker_verdict(FILTERED, SID) == ("done", 2), st.worker_verdict(FILTERED, SID))
for name, line in [
    ("no symbolic state", f"WARNING - Session {SID} has no symbolic state in the KG\n"),
    ("nothing extracted", f"WARNING - Session {SID} has no claim, fact, goal or task\n"),
    ("extraction failed", f"ERROR - Extraction failed for session_id={SID}\n"),
    ("detection crashed", f"ERROR - Failure detection failed for session_id={SID}\n"),
]:
    v = st.worker_verdict(PINNED + line, SID)
    check(f"pinned: {name} is an error, not 'no failure'", v is not None and v[0] == "error", v)
check("pinned: another session's error is not ours",
      st.worker_verdict(f"ERROR - Extraction failed for session_id={OTHER}\n", SID) is None)

# --- the API merges the reports of one code: 7 reports written, 2 failures listed ---
_api = {"sessionId": SID, "agents": ["gohort", "dynamo"],
        "cognitiveFailures": [{"name": "DC-4", "confidence": "low"}, {"name": "CC-1", "confidence": "low"}]}
status, got = st.await_verdict(SID, lambda: DONE7, lambda: _api, timeout=0, interval=0, sleep=lambda _: None)
check("7 reports, 2 codes in the API: done", status == "done" and got is _api, status)
status, _ = st.await_verdict(SID, lambda: DONE7, lambda: dict(_api, cognitiveFailures=[]),
                             timeout=0, interval=0, sleep=lambda _: None)
check("reports written but the API cache still empty: keep waiting", status == "timeout", status)

# --- reading the logs of several containers ---
_real_run = st.subprocess.run


class _Res:
    def __init__(self, out="", err=""):
        self.stdout, self.stderr = out, err


def _fake_run(names_by_service, logs):
    def run(cmd, **kw):
        if cmd[:2] == ["docker", "ps"]:
            svc = cmd[cmd.index("--filter") + 1].split("=")[-1]
            return _Res("\n".join(names_by_service.get(svc, [])))
        if cmd[:2] == ["docker", "logs"]:
            return _Res("", logs.get(cmd[2], ""))
        raise AssertionError(cmd)
    return run


try:
    st.subprocess.run = _fake_run({"failure-detection": ["scope-compose-failure-detection-1"],
                                   "ingestion": ["scope-compose-ingestion-1"]}, {})
    got = st.find_worker_containers()
    check("pinned SCOPE: failure-detection, then ingestion",
          got == ["scope-compose-failure-detection-1", "scope-compose-ingestion-1"], got)
    st.subprocess.run = _fake_run({"cognitive-failure": ["scope-compose-cognitive-failure-1"]}, {})
    got = st.find_worker_containers()
    check("older SCOPE: cognitive-failure alone", got == ["scope-compose-cognitive-failure-1"], got)
    st.subprocess.run = _fake_run({"ingestion": ["scope-compose-ingestion-1"]}, {})
    try:
        st.find_worker_containers()
        check("no failure worker is an error", False, "no exception")
    except RuntimeError as exc:
        check("no failure worker is an error", "failure-detection" in str(exc), exc)
    st.subprocess.run = _fake_run({}, {"ing": f"ERROR - Extraction failed for session_id={SID}\n", "fd": ""})
    text = st.docker_log_reader(["fd", "ing"])()
    check("an extraction error in the ingestion log is seen",
          (st.worker_verdict(text, SID) or ("",))[0] == "error", text)
finally:
    st.subprocess.run = _real_run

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
