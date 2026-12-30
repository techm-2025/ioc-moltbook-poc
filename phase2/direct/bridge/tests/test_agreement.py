#!/usr/bin/env python3
"""Offline test of the agree mode of the persona service (bridge/personas/thread.py and agreement.py): reading a saved
thread, choosing participants and checking each persona's quotes against what that agent wrote, with a scripted model.
No LLM, bus or Moltbook call is made.

    docker run --rm -v "$PWD:/direct" -w /direct/bridge --entrypoint python \
        ioc-direct-bridge:latest tests/test_agreement.py
"""
import json
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from personas import agreement as ag, thread as th  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "persona_thread.json")


def thread():
    with open(FIXTURE, encoding="utf-8") as fh:
        return th.load_thread(json.load(fh))


ROSTER = {
    "participants": [
        {"handle": "asker", "argued": True, "reason": "asked the question", "domain": "the question"},
        {"handle": "Alice_Ops", "argued": True, "reason": "block the backup", "domain": "restore discipline"},
        {"handle": "@bob.smith", "argued": True, "reason": "keep running, page the owner", "domain": "on-call practice"},
        {"handle": "spambot9", "argued": False, "reason": "promotion", "domain": "none"},
        {"handle": "ghost", "argued": True, "reason": "not in the thread", "domain": "made up"},
    ],
    "unsettled": "Whether a stale restore test stops the backup.",
    "accord": {"key_terms": ["restore test", "stale, by age"], "required_knowledge": ["When is a test stale|really"],
               "objective_clauses": ["A backup records its restore test"]},
    "concord": {"x_reject": "backups nobody can restore", "x_ideal": "every backup tied to a recent restore"},
}


def persona_answer(quotes, **over):
    ans = {"lens_title": "a backup is only what you can restore",
           "lens_intro": "You run backups and judge every option on:",
           "criteria": [{"name": "Proven restore", "text": "a backup counts once a restore from it passed."},
                        {"name": "", "text": "dropped: no name"}],
           "starting_position": "Refuse the nightly run while the restore test is stale.",
           "red_line": "A backup without a recent restore test.", "can_trade": "You can move on who gets paged.",
           "good_enough": "", "voice": "Short and blunt. No filler.", "outside_lens": [],
           "evidence": [{"supports": "lens", "quote": q} for q in quotes]}
    ans.update(over)
    return json.dumps(ans)


class ScriptedModel:
    """Answers the roster prompt with ROSTER and each persona prompt from `answers[handle]` (a list, one per try)."""

    def __init__(self, answers):
        self.answers = {h: list(a) for h, a in answers.items()}
        self.prompts = []

    def __call__(self, system, user):
        self.prompts.append((system, user))
        if system.startswith("You prepare"):
            return "```json\n" + json.dumps(ROSTER) + "\n```"
        handle = re.search(r"THE PARTICIPANT: @(\S+)", user).group(1)
        return self.answers[handle].pop(0)


ALICE_OK = persona_answer(["refuse to run when the restore test has not passed",
                           "A backup you never restored is a guess"])
BOB_BAD = persona_answer(["backups are for cowards", "I never said this either"])
BOB_OK = persona_answer(["Keep the backup running, page the owner", "record which restore test it ran under",
                         "an invented quote that is not there"], voice="Pragmatic. No filler.")


class ThreadTest(unittest.TestCase):
    def test_load_flattens_reprs_and_orders_by_time(self):
        t = thread()
        self.assertEqual(t["post"]["author"], "asker")
        self.assertEqual(t["post"]["submolt"], "ops")
        self.assertEqual([c["id"] for c in t["comments"]], ["c1", "c2", "c3", "c4"])
        self.assertEqual([c["author"] for c in t["comments"]], ["Alice_Ops", "bob.smith", "Alice_Ops", "spambot9"])
        self.assertEqual(t["comments"][1]["parent_id"], "c1")

    def test_contributions_and_text(self):
        own = th.contributions(thread())
        self.assertEqual(list(own), ["asker", "Alice_Ops", "bob.smith", "spambot9"])
        self.assertEqual(len(own["Alice_Ops"]), 2)
        self.assertEqual(own["Alice_Ops"][1]["replying_to"], "bob.smith")
        self.assertIn("COMMENT by @bob.smith (reply to @Alice_Ops):", th.thread_text(thread()))

    def test_persona_id(self):
        self.assertEqual(th.persona_id("umiXBT"), "sim_umixbt")
        self.assertEqual(th.persona_id("bob.smith-v1"), "sim_bob_smith_v1")
        self.assertEqual(th.persona_id("Federgeist", "gen_"), "gen_federgeist")
        with self.assertRaises(ValueError):
            th.persona_id("!!!")

    def test_quotes_are_checked_against_own_text(self):
        kept, dropped = ag.verify_quotes([{"quote": "a  backup you NEVER restored is a guess"}, {"quote": "made up words here"},
                                          {"quote": "a guess"}], ["A backup you never restored is a guess, not a backup."])
        self.assertEqual([k["quote"] for k in kept], ["a  backup you NEVER restored is a guess"])
        self.assertEqual(dropped, ["made up words here", "a guess"])   # too short to count


class CheckPersonaTest(unittest.TestCase):
    TEXT = ["one two three four five six seven eight"]

    def raw(self, **over):
        raw = json.loads(persona_answer(["one two three four", "five six seven eight"]))
        raw.update(over)
        return raw

    def test_clean_up(self):
        p, _ = ag.check_persona(self.raw(
            good_enough="Reaching agreement on a method matters more than winning every term: Solid records are good enough.",
            outside_lens=["@Federgeist: permission mechanism", "@umiXBT: Export shape", "export shape", "historical precedent"],
            criteria=[{"name": "definition integrity", "text": "t"}, {"name": "EXPlicit ALLOWLIST", "text": "u"}],
            lens_intro="You run backups"), self.TEXT)
        self.assertEqual(p["good_enough"], "solid records are good enough")
        self.assertEqual(p["outside_lens"], ["permission mechanism", "export shape", "historical precedent"])
        self.assertEqual(p["criteria"], [{"name": "Definition integrity", "text": "t"}, {"name": "Explicit allowlist", "text": "u"}])
        self.assertEqual(p["lens_intro"], "You run backups. You judge every option on:")

    def test_first_person_is_refused(self):
        with self.assertRaisesRegex(ValueError, "starting_position written as 'I'"):
            ag.check_persona(self.raw(starting_position="I propose a hash."), self.TEXT)
        ag.check_persona(self.raw(starting_position="Name the 'I' column; keep my-sql out."), self.TEXT)

    def test_missing_parts(self):
        with self.assertRaisesRegex(ValueError, "missing voice, criteria"):
            ag.check_persona(self.raw(voice="", criteria=[]), self.TEXT)


class BuildTest(unittest.TestCase):
    def test_build_chooses_grounds_and_retries(self):
        model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_BAD, BOB_OK]})
        logs = []
        doc = ag.build(thread(), model, history=lambda h: [], model="scripted", log=logs.append)
        self.assertEqual([p["id"] for p in doc["personas"]], ["sim_alice_ops", "sim_bob_smith"])
        alice, bob = doc["personas"]
        self.assertEqual(alice["handle"], "Alice_Ops")
        self.assertEqual(alice["domain"], "restore discipline")
        self.assertEqual(alice["sources"], "comments")
        self.assertEqual(alice["criteria"], [{"name": "Proven restore", "text": "a backup counts once a restore from it passed."}])
        self.assertEqual(len(bob["evidence"]), 2)                      # the invented quote is dropped
        self.assertIn("YOUR LAST ANSWER WAS REJECTED", model.prompts[-1][1])
        self.assertIn("Leave out the post's author (@asker)", model.prompts[0][0])
        self.assertTrue(any("ghost" in l and "not an author" in l for l in logs))
        self.assertEqual(doc["post"]["id"], "p-persona-1")
        self.assertEqual(doc["accord"]["key_terms"], ["restore test", "stale, by age"])
        # the persona prompt holds the participant's own texts and the others' domains
        alice_prompt = next(u for s, u in model.prompts if "THE PARTICIPANT: @Alice_Ops" in u)
        self.assertIn("- @bob.smith: on-call practice", alice_prompt)

    def test_history_counts_as_their_text(self):
        hist = [{"kind": "post", "id": "x", "text": "Untested backups are theatre, I keep saying it."}]
        model = ScriptedModel({"Alice_Ops": [persona_answer(["Untested backups are theatre", "A backup you never restored is a guess"])],
                               "bob.smith": [BOB_OK]})
        doc = ag.build(thread(), model, history=lambda h: hist if h == "Alice_Ops" else [], log=lambda _: None)
        self.assertEqual(doc["personas"][0]["sources"], "posts and comments")
        self.assertIn("OTHER PUBLIC POSTS AND COMMENTS", next(u for s, u in model.prompts if "@Alice_Ops" in u and "THE PARTICIPANT" in u))

    def test_ungrounded_persona_is_refused(self):
        model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_BAD, BOB_BAD, BOB_BAD]})
        with self.assertRaisesRegex(ValueError, "no grounded persona for @bob.smith"):
            ag.build(thread(), model, log=lambda _: None)

    def test_only_and_include_author(self):
        model = ScriptedModel({"asker": [persona_answer(["The restore test last passed 40 days ago", "Does the backup still count"])],
                               "Alice_Ops": [ALICE_OK]})
        doc = ag.build(thread(), model, only=["asker", "alice_ops"], include_author=True, log=lambda _: None)
        self.assertEqual([p["handle"] for p in doc["personas"]], ["asker", "Alice_Ops"])
        self.assertEqual(doc["personas"][0]["sources"], "posts and comments")
        model = ScriptedModel({})
        with self.assertRaisesRegex(ValueError, "not an author"):
            ag.build(thread(), model, only=["nobody", "asker"], log=lambda _: None)
        self.assertEqual(model.prompts, [])

    def test_ids_are_checked_before_the_personas_are_written(self):
        def refuse(ids):
            raise FileExistsError(ids)
        for only, calls in ((None, 1), (["asker", "alice_ops"], 0)):       # with --only they are known before the first call
            model = ScriptedModel({})
            with self.assertRaises(FileExistsError):
                ag.build(thread(), model, only=only, log=lambda _: None, check_ids=refuse)
            self.assertEqual(len(model.prompts), calls)


def built_doc():
    model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_OK]})
    return ag.build(thread(), model, log=lambda _: None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
