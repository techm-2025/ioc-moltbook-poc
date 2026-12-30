#!/usr/bin/env python3
"""Offline test of the persona service's scenarios (bridge/personas/scenario.py): rendering SOUL.md, scenario.env and
compose.yml, the file layout, what is never replaced without force, and that a saved rendering still comes out the same.
Scenarios of the failures mode are in test_persona_service.py. No LLM, bus or Moltbook call is made.

    python3 bridge/tests/test_scenario.py
"""
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
from personas import agreement as ag, persona_service as ps, scenario as sc  # noqa: E402
from test_agreement import built_doc  # noqa: E402

SAVED = os.path.join(HERE, "fixtures", "persona_render.txt")


def rendering(doc):
    return "".join([ag.render_soul(p, doc["personas"]) for p in doc["personas"]] + [sc.render_scenario_env(doc, "backup1")])


class RenderTest(unittest.TestCase):
    def test_soul_structure(self):
        doc = built_doc()
        soul = ag.render_soul(doc["personas"][0], doc["personas"])
        heads = re.findall(r"^## (.*)$", soul, flags=re.MULTILINE)
        self.assertEqual(len(heads), len(ag.SOUL_HEADINGS))
        for got, want in zip(heads, ag.SOUL_HEADINGS):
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
        env_text = sc.render_scenario_env(built_doc(), "backup1")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "scenario.env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(env_text)
            env = sc.read_scenario_env(path)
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
        text = sc.render_compose(built_doc(), "backup1", 8700)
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
            written = sc.write_files(doc, "backup1", root)
            rel = sorted(os.path.relpath(p, root).replace(os.sep, "/") for p in written)
            self.assertEqual(rel, ["hermes/agents/sim_alice_ops/SOUL.md", "hermes/agents/sim_bob_smith/SOUL.md",
                                   "scenarios/backup1/compose.yml", "scenarios/backup1/scenario.env"])
            with open(os.path.join(root, "scenarios", "backup1", "compose.yml")) as fh:
                self.assertEqual(re.findall(r"127\.0\.0\.1:(\d+):9119", fh.read()), ["8671", "8672"])
            sc.write_files(doc, "backup1", root)                         # same content: fine
            doc["personas"][1]["voice"] = "Edited by hand in personas.json. No filler."
            sc.write_files(doc, "backup1", root)                         # its own personas: re-rendered
            doc["personas"][1]["voice"] = "Another edit. No filler."
            with self.assertRaisesRegex(FileExistsError, "sim_bob_smith"):
                sc.write_files(doc, "backup3", root)                     # another scenario's: refused
            # a hand-written scenario.env owns nothing
            hand = os.path.join(root, "scenarios", "hand")
            os.makedirs(hand)
            with open(os.path.join(hand, "scenario.env"), "w") as fh:
                fh.write("AGENT_HANDLES=sim_alice_ops,sim_bob_smith\n")
            self.assertEqual(sc.owned_personas(hand), set())
            self.assertEqual(sc.owned_personas(os.path.join(root, "scenarios", "backup1")), {"sim_alice_ops", "sim_bob_smith"})
            # a hand-written persona with the same id is never replaced silently
            soul = os.path.join(root, "hermes", "agents", "sim_alice_ops", "SOUL.md")
            with open(soul, "w") as fh:
                fh.write("# hand-written\n")
            with self.assertRaisesRegex(FileExistsError, "sim_alice_ops"):
                sc.write_files(doc, "backup2", root)
            with open(soul) as fh:
                self.assertEqual(fh.read(), "# hand-written\n")
            self.assertFalse(os.path.exists(os.path.join(root, "scenarios", "backup2")))
            sc.write_files(doc, "backup2", root, force=True)
            with open(soul) as fh:
                self.assertIn("(simulated)", fh.read())
            with self.assertRaises(ValueError):
                sc.write_files(doc, "Bad Name", root)

    def test_cli_render_offline(self):
        doc = built_doc()
        with tempfile.TemporaryDirectory() as root:
            sc.save_doc(doc, root, "backup1")
            self.assertEqual(ps.main(["render", "--scenario", "backup1", "--root", root, "--port", "8800"]), 0)
            self.assertTrue(os.path.isfile(os.path.join(root, "hermes", "agents", "sim_bob_smith", "SOUL.md")))
            self.assertEqual(sc.load_doc(root, "backup1"), doc)

    def test_a_scenario_from_before_the_merge_still_owns_its_personas(self):
        doc = built_doc()
        with tempfile.TemporaryDirectory() as root:
            sc.write_files(doc, "backup1", root)
            for name in ("scenario.env", "compose.yml"):
                path = os.path.join(root, "scenarios", "backup1", name)
                with open(path) as fh:
                    text = fh.read()
                with open(path, "w") as fh:
                    fh.write(text.replace(sc.GENERATED_MARK, sc.OLD_MARK))
            doc["personas"][1]["voice"] = "Edited. No filler."
            sc.write_files(doc, "backup1", root)
            with open(path) as fh:
                self.assertIn(sc.GENERATED_MARK, fh.read())

    def test_a_scenario_written_by_hand_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "scenarios", "hand", "compose.yml")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as fh:
                fh.write("services: {}\n")
            with self.assertRaisesRegex(FileExistsError, "scenarios/hand/compose.yml"):
                sc.write_files(built_doc(), "hand", root)
            sc.write_files(built_doc(), "hand", root, force=True)

    def test_an_agent_with_a_skill_needs_force_and_loses_the_skill(self):
        doc = built_doc()
        with tempfile.TemporaryDirectory() as root:
            sc.write_files(doc, "backup1", root)
            skills = os.path.join(root, "hermes", "agents", "sim_alice_ops", "skills")
            os.makedirs(os.path.join(skills, "discussion-topic"))
            with self.assertRaisesRegex(FileExistsError, "sim_alice_ops"):
                sc.write_files(doc, "backup1", root)                     # even its own, with the same SOUL.md
            self.assertTrue(os.path.isdir(skills))
            sc.write_files(doc, "backup1", root, force=True)
            self.assertFalse(os.path.exists(skills))

    def test_bad_doc_is_refused(self):
        doc = built_doc()
        doc["personas"] = doc["personas"][:1]
        with self.assertRaisesRegex(ValueError, "at least two"):
            sc.validate_doc(doc)


class SavedRenderingTest(unittest.TestCase):
    """The renderer still gives the same files, byte for byte, as when fixtures/persona_render.txt was saved."""

    def test_same_files_as_saved(self):
        with open(SAVED, encoding="utf-8", newline="") as fh:
            self.assertEqual(rendering(built_doc()), fh.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)
