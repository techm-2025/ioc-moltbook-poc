#!/usr/bin/env python3
"""Offline test of the live conversation: the real forum (bridge/conversation.py) with the real agent side (the plugin's talk.py) and an
invented model, then what SCOPE is sent. No container, model, bus or SCOPE.

    python3 bridge/tests/test_conversation.py
"""
import asyncio
import importlib.util
import json
import random
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DIRECT = Path(__file__).resolve().parents[2]
PLUGIN = DIRECT / "agents/hermes/common/plugins/ioc_protocol"
sys.path[:0] = [str(DIRECT / "bridge"), str(PLUGIN)]
import conversation as cv  # noqa: E402
from simulator.personas.persona_service import load_thread  # noqa: E402

spec = importlib.util.spec_from_file_location("talk", PLUGIN / "talk.py")
talk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(talk)

THREAD = {"post": {"id": "p1", "title": "Is it safe?", "content": "What do you think?", "author": "Asker-1", "created_at": "2026-12-01T10:00:00Z"},
          "comments": [{"id": f"c{i}", "parent_id": "p1", "author": a, "content": f"old comment {i}", "created_at": f"2026-12-01T11:0{i}:00Z"}
                       for i, a in enumerate(["Bob", "carol_x", "Bob", "Asker-1", "carol_x", "Bob"])]}


async def simulate(thread, passes_after=99, first=None, first_of=None):
    log, talkers, busy, prompts, together, t0 = [], {}, set(), {}, [0], time.time()

    def note(who, text):   # 1 ms here is 1 s in the log
        log.append({"seq": len(log) + 1, "from": who, "text": text, "ts": t0 + (time.time() - t0) * 1000 + len(log) * 0.01})

    def publish(text):
        note("forum", text)
        for t in talkers.values():
            t.on_forum(talk.forum_message(text))
    forum = cv.Forum(thread, publish)

    def agent(me):
        async def ask(prompt, chat):
            assert chat == forum.run
            prompts.setdefault(me, []).append(prompt)
            busy.add(me)
            together[0] = max(together[0], len(busy))
            await asyncio.sleep(random.uniform(0.002, 0.02))
            busy.discard(me)
            if len(prompts[me]) == 1 and first and first_of in (None, me):
                return first
            newest = [int(n) for n in re.findall(r"^\[(\d+)\] (?:@|Orig)", prompt, re.M)] or [0]
            return '{"pass": true}' if len(prompts[me]) > passes_after else json.dumps(
                {"reply_to": newest[-1], "comment": f"I am {me} and this is answer {len(prompts[me])}."})

        async def post(text):
            note(me, text)
            forum.on_agent(me, json.loads(text))
        return talk.Talker(me, forum.run, ask, post)
    talkers.update({a: agent(a) for a in forum.names})
    forum.open()
    for _ in range(600):
        await asyncio.sleep(0.005)
        if forum.closed and not busy:
            break
    return forum, log, prompts, together[0]


def run(**kw):
    return asyncio.run(simulate(load_thread(THREAD), **kw))


class ConversationTest(unittest.TestCase):
    def test_closes_when_full(self):
        forum, _, prompts, together = run()
        self.assertTrue(forum.closed)
        self.assertEqual(len(forum.comments), 6)
        self.assertGreaterEqual(together, 2)                                       # they write at the same time
        ids = {"p1"} | {c["id"] for c in forum.comments}
        self.assertTrue(all(c["parent_id"] in ids for c in forum.comments))
        self.assertFalse(any("old comment" in p for ps in prompts.values() for p in ps))
        own = {a: f"@{n}, replying" for a, n in forum.names.items()}
        self.assertFalse(any(own[a] in p for a, ps in prompts.items() for p in ps))   # own words never shown as another's

    def test_closes_when_nobody_has_more_to_say(self):
        forum, *_ = run(passes_after=1)
        self.assertTrue(forum.closed)
        self.assertTrue(0 < len(forum.comments) < 6)

    def test_asks_again_after_a_wrong_form(self):
        _, _, prompts, _ = run(first="no JSON here")
        self.assertTrue(all("not in the right form" in ps[1] for ps in prompts.values()))

    def test_another_runs_messages_are_ignored(self):
        forum = cv.Forum(load_thread(THREAD), lambda text: None)
        forum.on_agent("bob", {"run": "old", "comment": "words from an earlier run", "reply_to": 0, "seen": 0})
        forum.on_agent("financeguard", {"run": forum.run, "comment": "not one of the authors", "reply_to": 0, "seen": 0})
        self.assertEqual(forum.comments, [])

    def test_turns_hold_exactly_what_was_read(self):
        forum, log, _, _ = run()
        every = cv.turns(log, load_thread(THREAD)["post"])
        self.assertEqual([t["text"] for t in every[1:]], [c["content"] for c in forum.comments])
        for t in every[1:]:
            self.assertTrue(t["to"] <= t["seen"] < t["n"])
            self.assertTrue(all(every[i]["end"] < t["start"] for i in range(t["seen"] + 1)))
            shown = cv.seen_text("post", every, t)
            for x in every[1:]:
                self.assertEqual(f"[Turn {x['n']}," in shown, x["n"] <= t["seen"])

    def test_short_and_repeated_comments_do_not_end_it(self):
        short = json.dumps({"reply_to": 0, "comment": "I agree."})
        forum, log, _, _ = run(first=short)
        self.assertIn("I agree.", [c["content"] for c in forum.comments])
        forum, log, _, _ = run(first=json.dumps({"reply_to": 0, "comment": "New in the thread: [0] Original Post"}), first_of="bob")
        self.assertEqual(len(forum.comments), 6)
        self.assertFalse(any("New in the thread" in c["content"] for c in forum.comments))
        self.assertEqual(len(cv.turns(log, load_thread(THREAD)["post"])), 7)

    def test_a_small_thread_is_refused_before_anything_is_paid(self):
        small = dict(THREAD, comments=THREAD["comments"][:3])
        with self.assertRaisesRegex(ValueError, "at least 4 comments"):
            cv.compose(load_thread(small), Path(tempfile.mkdtemp()))

    def test_what_was_said_is_kept_when_the_conversation_fails(self):
        class Bus:
            def __init__(self):
                self.log = []

            def last(self):
                return len(self.log)

            def post(self, who, text):
                self.log.append({"seq": len(self.log) + 1, "from": who, "text": text, "ts": time.time()})
                d = json.loads(text)
                if d.get("forum") == 0:
                    self.post("bob", json.dumps({"run": d["run"], "comment": "My one and only comment.", "reply_to": 0, "seen": 0}))

            def fetch(self, after):
                return self.log[after:], len(self.log)
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(cv, "QUIET", 0.2), self.assertRaisesRegex(RuntimeError, "no agent has said anything"):
            cv.converse(load_thread(THREAD), out, Bus())
        saved = json.loads((out / "conversation.json").read_text(encoding="utf-8"))
        self.assertEqual([c["content"] for c in saved["comments"]], ["My one and only comment."])
        self.assertTrue((out / "bus.json").exists())

    def test_waits_longer_than_an_agent_needs_for_two_tries(self):
        self.assertGreater(cv.QUIET, 2 * 240)

    def test_compose(self):
        with tempfile.TemporaryDirectory() as d:
            ids = cv.compose(load_thread(THREAD), Path(d))
            text = Path(d, "compose.yml").read_text(encoding="utf-8")
        self.assertEqual(ids, ["asker_1", "bob", "carol_x"])
        self.assertEqual(text.count("config.conversation.template.yaml:/opt/agent-def/common/config.template.yaml:ro"), 3)
        self.assertNotIn("run_scenario", text)


if __name__ == "__main__":
    unittest.main()
