#!/usr/bin/env python3
"""Offline test of the persona step (bridge/persona_builder.py): reading a saved thread, choosing participants and
checking each persona's quotes against what that agent wrote (with a scripted model), rendering SOUL.md, scenario.env
and compose.yml, the file layout, and that the hand-written fail23 scenario renders back to the same files. No LLM,
bus or Moltbook call is made.

    docker run --rm -v "$PWD:/direct" -w /direct/bridge -e DIRECT_ROOT=/direct --entrypoint python \
        ioc-direct-bridge:latest tests/test_persona_builder.py

(the fail23 round trip needs DIRECT_ROOT, the direct/ stack with scenarios/ and hermes/agents/; without it, it is skipped)
"""
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import persona_builder as pb  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "persona_thread.json")
ROOT = os.getenv("DIRECT_ROOT") or os.path.join(HERE, "..", "..")


def thread():
    with open(FIXTURE, encoding="utf-8") as fh:
        return pb.load_thread(json.load(fh))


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
        own = pb.contributions(thread())
        self.assertEqual(list(own), ["asker", "Alice_Ops", "bob.smith", "spambot9"])
        self.assertEqual(len(own["Alice_Ops"]), 2)
        self.assertEqual(own["Alice_Ops"][1]["replying_to"], "bob.smith")
        self.assertIn("COMMENT by @bob.smith (reply to @Alice_Ops):", pb.thread_text(thread()))

    def test_persona_id(self):
        self.assertEqual(pb.persona_id("umiXBT"), "sim_umixbt")
        self.assertEqual(pb.persona_id("bob.smith-v1"), "sim_bob_smith_v1")
        self.assertEqual(pb.persona_id("Federgeist", "gen_"), "gen_federgeist")
        with self.assertRaises(ValueError):
            pb.persona_id("!!!")

    def test_quotes_are_checked_against_own_text(self):
        kept, dropped = pb.verify_quotes([{"quote": "a  backup you NEVER restored is a guess"}, {"quote": "made up words here"},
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
        p, _ = pb.check_persona(self.raw(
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
            pb.check_persona(self.raw(starting_position="I propose a hash."), self.TEXT)
        pb.check_persona(self.raw(starting_position="Name the 'I' column; keep my-sql out."), self.TEXT)

    def test_missing_parts(self):
        with self.assertRaisesRegex(ValueError, "missing voice, criteria"):
            pb.check_persona(self.raw(voice="", criteria=[]), self.TEXT)


class BuildTest(unittest.TestCase):
    def test_build_chooses_grounds_and_retries(self):
        model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_BAD, BOB_OK]})
        logs = []
        doc = pb.build(thread(), model, history=lambda h: [], model="scripted", log=logs.append)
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
        doc = pb.build(thread(), model, history=lambda h: hist if h == "Alice_Ops" else [], log=lambda _: None)
        self.assertEqual(doc["personas"][0]["sources"], "posts and comments")
        self.assertIn("OTHER PUBLIC POSTS AND COMMENTS", next(u for s, u in model.prompts if "@Alice_Ops" in u and "THE PARTICIPANT" in u))

    def test_ungrounded_persona_is_refused(self):
        model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_BAD, BOB_BAD, BOB_BAD]})
        with self.assertRaisesRegex(ValueError, "no grounded persona for @bob.smith"):
            pb.build(thread(), model, log=lambda _: None)

    def test_only_and_include_author(self):
        model = ScriptedModel({"asker": [persona_answer(["The restore test last passed 40 days ago", "Does the backup still count"])],
                               "Alice_Ops": [ALICE_OK]})
        doc = pb.build(thread(), model, only=["asker", "alice_ops"], include_author=True, log=lambda _: None)
        self.assertEqual([p["handle"] for p in doc["personas"]], ["asker", "Alice_Ops"])
        self.assertEqual(doc["personas"][0]["sources"], "posts and comments")
        with self.assertRaisesRegex(ValueError, "not an author"):
            pb.build(thread(), ScriptedModel({}), only=["nobody", "asker"], log=lambda _: None)


def built_doc():
    model = ScriptedModel({"Alice_Ops": [ALICE_OK], "bob.smith": [BOB_OK]})
    return pb.build(thread(), model, log=lambda _: None)


class RenderTest(unittest.TestCase):
    def test_soul_structure(self):
        doc = built_doc()
        soul = pb.render_soul(doc["personas"][0], doc["personas"])
        heads = re.findall(r"^## (.*)$", soul, flags=re.MULTILINE)
        self.assertEqual(len(heads), len(pb.SOUL_HEADINGS))
        for got, want in zip(heads, pb.SOUL_HEADINGS):
            self.assertTrue(got.startswith(want), (got, want))
        self.assertTrue(soul.startswith("# sim_alice_ops (simulated)\n\nYou are **sim_alice_ops**, a persona reconstructed "
                                        "from the public Moltbook comments of @Alice_Ops, for a simulated ACCORD/CONCORD run."))
        self.assertIn("You are one of two participants (with sim_bob_smith)", soul)
        self.assertIn("Your CONCORD id is `sim_alice_ops`.", soul)
        self.assertIn("## Outside your lens\nOn-call practice belong to the others.", soul)
        self.assertIn("A backup without a recent restore test. You can move on who gets paged.", soul)
        self.assertIn("matters more than winning every term.\n", soul)
        self.assertNotIn("restore discipline", soul)                     # its own domain is not "outside"

    def test_scenario_env_reads_like_run_scenario(self):
        env_text = pb.render_scenario_env(built_doc(), "backup1")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "scenario.env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(env_text)
            env = pb.read_scenario_env(path)
        self.assertEqual(env["POST_ID"], "p-persona-1")
        self.assertEqual(env["AGENT_HANDLES"], "sim_alice_ops,sim_bob_smith")
        self.assertEqual(env["OBSERVE_APP_NAME"], "moltbook-sim-personas")
        self.assertEqual(env["ACCORD_ENABLED"], "true")
        self.assertEqual(env["ACCORD_KEY_TERMS"], "restore test,stale; by age")    # no comma inside a term
        self.assertEqual(env["ACCORD_REQUIRED_KNOWLEDGE"], "When is a test stale/really")  # no '|' inside an item
        self.assertEqual(env["CONCORD_X_IDEAL"], "every backup tied to a recent restore")
        for line in env_text.splitlines():
            self.assertTrue(line == "" or line.startswith("#") or re.match(r"[A-Z_]+=", line), line)

    def test_compose(self):
        text = pb.render_compose(built_doc(), "backup1", 8700)
        self.assertIn("  sim_alice_ops:\n    extends:\n      file: docker-compose.yml\n      service: careermax\n"
                      "    container_name: ioc_direct_spoke_sim_alice_ops\n", text)
        self.assertEqual(re.findall(r"127\.0\.0\.1:(\d+):9119", text), ["8700", "8701"])
        self.assertIn("      CONCORD_AGENT_NAME: sim_bob_smith\n", text)
        self.assertTrue(text.endswith("volumes:\n  hermes-sim_alice_ops-data:\n  hermes-sim_bob_smith-data:\n"))


class FilesTest(unittest.TestCase):
    def test_layout_clash_force_and_ports(self):
        doc = built_doc()
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "scenarios", "other"))
            with open(os.path.join(root, "scenarios", "other", "compose.yml"), "w") as fh:
                fh.write('      - "127.0.0.1:8661:9119"\n')
            written = pb.write_files(doc, "backup1", root)
            rel = sorted(os.path.relpath(p, root).replace(os.sep, "/") for p in written)
            self.assertEqual(rel, ["hermes/agents/sim_alice_ops/SOUL.md", "hermes/agents/sim_bob_smith/SOUL.md",
                                   "scenarios/backup1/compose.yml", "scenarios/backup1/scenario.env"])
            with open(os.path.join(root, "scenarios", "backup1", "compose.yml")) as fh:
                self.assertEqual(re.findall(r"127\.0\.0\.1:(\d+):9119", fh.read()), ["8671", "8672"])
            pb.write_files(doc, "backup1", root)                         # same content: fine
            doc["personas"][1]["voice"] = "Edited by hand in personas.json. No filler."
            pb.write_files(doc, "backup1", root)                         # its own personas: re-rendered
            doc["personas"][1]["voice"] = "Another edit. No filler."
            with self.assertRaisesRegex(FileExistsError, "sim_bob_smith"):
                pb.write_files(doc, "backup3", root)                     # another scenario's: refused
            # a hand-written scenario.env owns nothing
            hand = os.path.join(root, "scenarios", "hand")
            os.makedirs(hand)
            with open(os.path.join(hand, "scenario.env"), "w") as fh:
                fh.write("AGENT_HANDLES=sim_alice_ops,sim_bob_smith\n")
            self.assertEqual(pb.owned_personas(hand), set())
            self.assertEqual(pb.owned_personas(os.path.join(root, "scenarios", "backup1")), {"sim_alice_ops", "sim_bob_smith"})
            # a hand-written persona with the same id is never replaced silently
            soul = os.path.join(root, "hermes", "agents", "sim_alice_ops", "SOUL.md")
            with open(soul, "w") as fh:
                fh.write("# hand-written\n")
            with self.assertRaisesRegex(FileExistsError, "sim_alice_ops"):
                pb.write_files(doc, "backup2", root)
            with open(soul) as fh:
                self.assertEqual(fh.read(), "# hand-written\n")
            self.assertFalse(os.path.exists(os.path.join(root, "scenarios", "backup2")))
            pb.write_files(doc, "backup2", root, force=True)
            with open(soul) as fh:
                self.assertIn("(simulated)", fh.read())
            with self.assertRaises(ValueError):
                pb.write_files(doc, "Bad Name", root)

    def test_cli_render_offline(self):
        doc = built_doc()
        with tempfile.TemporaryDirectory() as root:
            pb.save_doc(doc, root, "backup1")
            self.assertEqual(pb._main(["render", "--scenario", "backup1", "--root", root, "--port", "8800"]), 0)
            self.assertTrue(os.path.isfile(os.path.join(root, "hermes", "agents", "sim_bob_smith", "SOUL.md")))
            self.assertEqual(pb.load_doc(root, "backup1"), doc)

    def test_bad_doc_is_refused(self):
        doc = built_doc()
        doc["personas"] = doc["personas"][:1]
        with self.assertRaisesRegex(ValueError, "at least two"):
            pb.validate_doc(doc)


@unittest.skipUnless(os.path.isfile(os.path.join(ROOT, "scenarios", "fail23", "scenario.env")),
                     "no fail23 scenario under DIRECT_ROOT")
class Fail23RoundTrip(unittest.TestCase):
    """The renderer reproduces the hand-written fail23 files from their parsed content."""

    def read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
            return fh.read().replace("\r\n", "\n")

    def test_souls(self):
        doc = pb.import_scenario(ROOT, "fail23")
        self.assertEqual(len(doc["personas"]), 6)
        for p in doc["personas"]:
            self.assertEqual(pb.render_soul(p, doc["personas"]), self.read("hermes", "agents", p["id"], "SOUL.md"), p["id"])

    def test_compose_and_env(self):
        doc = pb.import_scenario(ROOT, "fail23")
        strip = lambda t: "\n".join(l for l in t.split("\n") if not l.startswith("#"))
        self.assertEqual(strip(pb.render_compose(doc, "fail23", 8661)), strip(self.read("scenarios", "fail23", "compose.yml")))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "scenario.env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(pb.render_scenario_env(doc, "fail23"))
            self.assertEqual(pb.read_scenario_env(path),
                             pb.read_scenario_env(os.path.join(ROOT, "scenarios", "fail23", "scenario.env")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
