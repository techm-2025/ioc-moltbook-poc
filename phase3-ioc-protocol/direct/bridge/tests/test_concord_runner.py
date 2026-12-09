"""ConcordRunner (the bridge as initiator) against four ConcordNode participants on an in-memory bus.

The participants run in a background thread (asyncio); the runner is synchronous, as in the bridge.
Run from phase3-ioc-protocol/direct/bridge:   python3 -m unittest tests.test_concord_runner -v     (stdlib only)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(V3, "vendor"))
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "concord_room"))
sys.path.insert(0, os.path.join(V3, "hermes", "tests"))

from concord_runner import ConcordRunner, normalised, transcript  # noqa: E402
from node import ConcordNode  # noqa: E402
from test_concord_node import NAMES, FakeModel, models_split  # noqa: E402


class MemBus:
    def __init__(self):
        self.lock, self.msgs = threading.Lock(), []

    def post(self, sender, text):
        with self.lock:
            self.msgs.append({"seq": len(self.msgs) + 1, "from": sender, "text": text, "ts": time.time()})
            return len(self.msgs)

    def fetch(self, after):
        with self.lock:
            out = [m for m in self.msgs if m["seq"] > after]
        return out, (out[-1]["seq"] if out else after)

    def last(self):
        with self.lock:
            return len(self.msgs)


class Participants(threading.Thread):
    """The four agents, each reading the bus and answering with a scripted model."""

    def __init__(self, bus, models):
        super().__init__(daemon=True)
        self.bus, self.models, self.stop = bus, models, threading.Event()

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        tmp = tempfile.mkdtemp()
        loop = asyncio.get_running_loop()
        nodes = {}
        for n in NAMES:
            async def bc(text, n=n):
                self.bus.post(n, text)
            nodes[n] = ConcordNode(n, bc, self.models[n], store_path=os.path.join(tmp, n + ".json"))
        tasks = [asyncio.create_task(node.run_forever(poll=0.05)) for node in nodes.values()]
        cursor = 0
        while not self.stop.is_set():
            msgs, cursor = self.bus.fetch(cursor)
            for m in msgs:
                for n, node in nodes.items():
                    if m["from"] != n:
                        await node.on_message(m["text"])
            await asyncio.sleep(0.05)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def run_bridge(models, budget=3, **kw):
    bus = MemBus()
    parts = Participants(bus, models)
    parts.start()
    try:
        runner = ConcordRunner(bus, NAMES, poll_seconds=0.05, overall_timeout=kw.pop("overall_timeout", 30),
                               state_path=os.path.join(tempfile.mkdtemp(), "bridge.json"))
        payload = runner.run({"id": "p1", "title": "NYU or ASU"}, "Choose NYU (no aid) or ASU ($25k/yr scholarship)",
                             "heavy debt, no job leads, lost aid", "no debt, strong placement, thriving, safe renewal",
                             params={"satisfaction_threshold": "0.6", "B": budget, "timeout": 5, "retries": 1})
    finally:
        parts.stop.set()
        parts.join(timeout=3)
    return payload, bus


class RunnerTests(unittest.TestCase):
    def test_success_after_repair_gives_a_publishable_payload(self):
        payload, bus = run_bridge(models_split())
        self.assertEqual(payload["status"], "session_complete")
        self.assertEqual(payload["plan"]["outcome"], "SUCCESS")
        self.assertIn("safeguards", payload["plan"]["winning_candidate"]["candidate"])
        self.assertEqual(payload["plan"]["repair_rounds"], 1)
        scores = payload["plan"]["normalised_scores"]
        self.assertEqual(set(scores), set(NAMES))
        self.assertTrue(all(s is not None and s >= 0.6 for s in scores.values()), scores)
        speakers = {m["sender_handle"] for m in payload["messages"]}
        self.assertTrue(set(NAMES) <= speakers)               # every agent's own words reach the summariser
        self.assertTrue(any(m["kind"] == "result" for m in payload["messages"]))
        self.assertEqual(payload["expected_agents"], NAMES)

    def test_the_run_record_has_the_whole_run_for_scope(self):
        payload, _ = run_bridge(models_split())
        rec = json.loads(json.dumps(payload["concord_run"]))           # what the replayed span carries
        self.assertEqual(rec["agents"], NAMES)
        self.assertEqual(rec["outcome"], "SUCCESS")
        self.assertEqual(rec["winner"], payload["plan"]["winning_candidate"]["id"])
        self.assertEqual(rec["rounds"], 1)
        self.assertEqual(set(rec["anchors"]), set(NAMES))
        self.assertEqual({c["round"] for c in rec["candidates"].values()}, {0, 1})
        self.assertEqual({c["by"] for c in rec["candidates"].values() if c["round"] == 0}, set(NAMES))
        for agent in NAMES:                                              # every agent rated every candidate
            self.assertEqual(set(rec["scores"][agent]), set(rec["candidates"]))
        self.assertTrue(all(isinstance(v["raw"], float) for a in rec["scores"].values() for v in a.values()))
        self.assertTrue(0 < rec["params"]["satisfaction_threshold"] <= 1)           # a fraction, not millionths
        phases = [p for _, p in rec["marks"]]
        self.assertEqual(phases[0], "anchors")
        self.assertTrue({"scores", "repair", "after_commit"} <= set(phases))
        self.assertEqual([t for t, _ in rec["marks"]], sorted(t for t, _ in rec["marks"]))

    def test_best_effort_is_not_publishable(self):
        models = models_split()
        models["riskanalyst"].ratings["safeguards"] = 10
        payload, _ = run_bridge(models, budget=2)
        self.assertEqual(payload["plan"]["outcome"], "BEST_EFFORT")
        self.assertEqual(payload["status"], "session_best_effort_no_public_summary")

    def test_silent_agent_aborts_the_run(self):
        models = models_split()

        async def silent(prompt, run_id):
            await asyncio.sleep(3600)
        models["studentlife"] = silent
        payload, _ = run_bridge(models, overall_timeout=60)
        self.assertEqual(payload["plan"]["outcome"], "ABORTED")
        self.assertEqual(payload["status"], "session_failed_no_public_summary")
        self.assertEqual((payload["session"]["reason"] or {}).get("reason"), "missing-agent")

    def test_overall_timeout_returns_a_timeout_status(self):
        async def never(prompt, run_id):
            await asyncio.sleep(3600)
        payload, _ = run_bridge({n: never for n in NAMES}, overall_timeout=1.0)
        self.assertEqual(payload["status"], "bridge_timeout_no_public_summary")

    def test_transcript_helpers(self):
        payload, bus = run_bridge(models_split())
        run_id = payload["coordination_session_id"]
        tr = transcript(bus.msgs, run_id)
        self.assertIn("seed-careermax", tr["candidates"])
        self.assertIsNotNone(normalised(tr, "careermax", "seed-careermax"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
