#!/usr/bin/env python3
"""Offline test of the initiator's choices (bridge/protocols/initiator_inputs.py) and of the bridge using
them: key terms, objective clauses and required knowledge drawn from the agents' frame, CONCORD
anchors from the locked contract, and fixed-value fallbacks when the agents can't be used. No LLM,
bus or Moltbook call is made.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_initiator_inputs.py
"""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
from protocols import initiator_inputs as ii  # noqa: E402

TASK = "State University or City College for computer science?"
BODY = ("My daughter got into State University ($24,000 per year) and City College ($18,000 per year). State places 80% "
        "of CS students in internships, City 55%. She wants to stay within 2 hours of home and graduate with under "
        "$40,000 of debt.")
FRAME = [
    {"id": "a1", "text": "the student needs a paid internship during the degree", "support": 3},
    {"id": "a2", "text": "the student must get home at least once a month", "support": 2},
    {"id": "a3", "text": "total debt at graduation stays under $40,000", "support": 4},
]
CONTRACT = {"problem_frame": FRAME, "glossary": [{"term": "paid internship", "definition": "a salaried placement"}],
            "verifiable_objective": {"checks": [{"criterion": "debt under $40,000", "assigned_to": "financeguard"}]}}
CFG = bs.BridgeConfig(moltbook_api_key="k")


def asker(reply):
    calls = []

    def ask(system, user):
        calls.append((system, user))
        if isinstance(reply, Exception):
            raise reply
        return reply
    return ask, calls


class KeyTerms(unittest.TestCase):
    def test_terms_come_from_the_frame_and_others_are_dropped(self):
        ask, calls = asker(json.dumps({"key_terms": ["paid internship", "home", "scholarship renewal", "$40,000"]}))
        init = ii.Initiator(CFG, ask)
        self.assertEqual(init.key_terms(TASK, FRAME), ["paid internship", "home"])
        self.assertIn("[a1] (atom, stated by 3)", calls[0][1])                  # the model sees the agents' frame...
        self.assertNotIn("80%", calls[0][1])                               # ...not the raw post
        self.assertEqual(init.choices["key_terms"]["source"], "agents")
        self.assertEqual(list(init.choices["key_terms"]["dropped"]), ["scholarship renewal", "$40,000"])

    def test_names_of_options_are_dropped(self):
        """Agents asked to define "State University" invent what it is; a word capitalised only at a sentence start stays."""
        frame = [{"id": "s1", "text": "State University costs more than City College.", "support": 2},
                 {"id": "s2", "text": "Budget matters: the budget is $25,000 a year.", "support": 3}]
        kept, dropped = ii.parse_key_terms(json.dumps({"key_terms": ["State University", "City College", "budget"]}), frame)
        self.assertEqual(kept, ["budget"])
        self.assertEqual(dropped, ("State University", "City College"))
        self.assertTrue(ii.looks_like_name("City College", frame[0]["text"]))
        self.assertFalse(ii.looks_like_name("Budget", frame[1]["text"]))

    def test_no_term_in_the_frame_falls_back_to_the_fixed_terms(self):
        init = ii.Initiator(CFG, asker(json.dumps({"key_terms": ["scholarship renewal"]}))[0])
        self.assertEqual(init.key_terms(TASK, FRAME), list(CFG.accord_key_terms))
        self.assertIn("none of the nominated terms occurs", init.choices["key_terms"]["note"])

    def test_an_empty_frame_never_calls_the_model(self):
        ask, calls = asker("{}")
        self.assertEqual(ii.Initiator(CFG, ask).key_terms(TASK, []), list(CFG.accord_key_terms))
        self.assertEqual(calls, [])


class Checks(unittest.TestCase):
    def test_objective_clauses_are_frame_atoms_picked_by_id(self):
        reply = {"required_knowledge": ["internship rates", "travel time from home"], "objective_clauses": ["a3", "a1", "zz"]}
        knowledge, clauses = ii.Initiator(CFG, asker(json.dumps(reply))[0]).checks(TASK, FRAME)
        self.assertEqual(knowledge, ["internship rates", "travel time from home"])
        self.assertEqual(clauses, [FRAME[2]["text"], FRAME[0]["text"]])

    def test_clauses_that_name_no_atom_fall_back(self):
        reply = {"required_knowledge": ["a", "b"], "objective_clauses": ["graduate debt-free"]}
        init = ii.Initiator(CFG, asker(json.dumps(reply))[0])
        self.assertEqual(init.checks(TASK, FRAME), (list(CFG.accord_required_knowledge), list(CFG.accord_objective_clauses)))
        self.assertEqual(init.choices["checks"]["source"], "fixed")


class Anchors(unittest.TestCase):
    def test_anchors_come_from_the_contract(self):
        reply = {"x_reject": "She owes over $40,000 and has no internship.", "x_ideal": "She owes under $40,000 and was paid as an intern."}
        ask, calls = asker(json.dumps(reply))
        self.assertEqual(ii.Initiator(CFG, ask).anchors(CONTRACT), (reply["x_reject"], reply["x_ideal"]))
        self.assertIn("paid internship: a salaried placement", calls[0][1])

    def test_an_outcome_naming_an_option_is_asked_again(self):
        contract = dict(CONTRACT, problem_frame=[{"id": "s1", "text": "State University places 80% in paid internships", "support": 2}])
        replies = iter([json.dumps({"x_reject": "No internship.", "x_ideal": "She attends State University with an internship."}),
                        json.dumps({"x_reject": "No paid internship.", "x_ideal": "A paid internship within budget."})])
        prompts = []

        def ask(system, user):
            prompts.append(user)
            return next(replies)
        self.assertEqual(ii.Initiator(CFG, ask).anchors(contract), ("No paid internship.", "A paid internship within budget."))
        self.assertIn("name an option (State University)", prompts[1])

    def test_without_a_contract_the_fixed_anchors_are_used(self):
        ask, calls = asker("{}")
        init = ii.Initiator(CFG, ask)
        self.assertEqual(init.anchors(None), (CFG.concord_x_reject, CFG.concord_x_ideal))
        self.assertEqual(calls, [])
        self.assertIn("ACCORD is off", init.choices["anchors"]["note"])

    def test_identical_anchors_fall_back(self):
        init = ii.Initiator(CFG, asker(json.dumps({"x_reject": "same", "x_ideal": "same"}))[0])
        self.assertEqual(init.anchors(CONTRACT), (CFG.concord_x_reject, CFG.concord_x_ideal))


class Fallbacks(unittest.TestCase):
    def test_a_failed_call_falls_back_with_the_reason(self):
        init = ii.Initiator(CFG, asker(RuntimeError("proxy down"))[0])
        self.assertEqual(init.key_terms(TASK, FRAME), list(CFG.accord_key_terms))
        self.assertIn("RuntimeError: proxy down", init.choices["key_terms"]["note"])

    def test_fixed_mode_and_no_model_never_ask(self):
        ask, calls = asker("{}")
        fixed = ii.Initiator(bs.BridgeConfig(moltbook_api_key="k", initiator_inputs="fixed"), ask)
        self.assertEqual(fixed.key_terms(TASK, FRAME), list(CFG.accord_key_terms))
        self.assertEqual(calls, [])
        self.assertIn("INITIATOR_INPUTS=fixed", fixed.choices["key_terms"]["note"])
        none = ii.Initiator(CFG, None)
        none.key_terms(TASK, FRAME)
        self.assertIn("no LLM to ask", none.choices["key_terms"]["note"])

    def test_render_says_where_each_choice_came_from(self):
        self.assertIn("from the agents", ii.render("key_terms", ii.Choice({"key_terms": ["home"]}, "agents")))
        self.assertIn("FIXED values (why)", ii.render("anchors", ii.Choice({"x_reject": "r", "x_ideal": "i"}, "fixed", "why")))


def make_bridge(accord: str):
    for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", ""), ("BUS_URL", "http://bus.invalid"),
                 ("ACCORD_ENABLED", accord), ("BRIDGE_STATE_PATH", os.path.join(tempfile.mkdtemp(), "s.json"))):
        os.environ[k] = v
    bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
    os.environ["ACCORD_ENABLED"] = ""
    return bridge


class BridgeUsesTheInitiator(unittest.TestCase):
    def setUp(self):
        self.seen = {}
        self.render = bs.render_contract
        bs.render_contract = lambda contract: ""

    def tearDown(self):
        bs.render_contract = self.render

    def concord_run(self, topic, context, x_reject, x_ideal, params=None, on_started=None, agents=None):
        self.seen["concord"] = (x_reject, x_ideal)
        self.seen["agents"], self.seen["context"] = agents, context
        return {"status": "session_complete", "messages": []}

    def test_accord_gets_the_initiator_and_concord_the_contract_anchors(self):
        bridge = make_bridge("1")
        self.assertIsNone(bridge.initiator_ask)                   # no key: no LLM to ask
        anchors = {"x_reject": "She misses every goal.", "x_ideal": "She meets every goal."}
        bridge.initiator_ask = asker(json.dumps(anchors))[0]

        def accord_run(context, terms, knowledge, clauses):
            self.seen["accord"] = (bridge.accord.initiator, terms)
            return {"status": "locked", "contract": CONTRACT}
        bridge.accord = SimpleNamespace(run=accord_run, announce=None, initiator=None)
        bridge.concord = SimpleNamespace(run=self.concord_run, announce=None)
        payload = bridge._negotiate({"id": "p1", "title": TASK, "content": BODY})
        self.assertIsInstance(self.seen["accord"][0], ii.Initiator)
        self.assertEqual(self.seen["accord"][1], CFG.accord_key_terms)   # only the fallback; nominated after FRAME
        self.assertEqual(self.seen["concord"], (anchors["x_reject"], anchors["x_ideal"]))
        self.assertEqual(payload["initiator_inputs"]["anchors"]["source"], "agents")

    def test_concord_participants_are_the_locked_roster(self):
        """The paper: the Intent Contract's Roster says who takes part; CONCORD keeps the configured order."""
        bridge = make_bridge("1")
        contract = dict(CONTRACT, roster=[{"identity": "riskanalyst", "roles": ["risk"]}, {"identity": "financeguard"}])
        bridge.accord = SimpleNamespace(run=lambda *a: {"status": "locked", "contract": contract}, announce=None, initiator=None)
        bridge.concord = SimpleNamespace(run=self.concord_run, announce=None)
        bridge._negotiate({"id": "p1", "title": TASK, "content": BODY})
        self.assertEqual(self.seen["agents"], ["financeguard", "riskanalyst"])

    def test_without_accord_concord_uses_the_fixed_anchors(self):
        bridge = make_bridge("")
        bridge.initiator_ask = asker("{}")[0]
        bridge.concord = SimpleNamespace(run=self.concord_run, announce=None)
        payload = bridge._negotiate({"id": "p1", "title": TASK, "content": BODY})
        self.assertEqual(self.seen["concord"], (CFG.concord_x_reject, CFG.concord_x_ideal))
        self.assertEqual(payload["initiator_inputs"]["anchors"]["source"], "fixed")
        self.assertEqual(self.seen["agents"], list(CFG.agent_handles))      # no roster: the configured agents


class FullText(unittest.TestCase):
    def bridge(self, get_post):
        bridge = make_bridge("")
        bridge.moltbook = SimpleNamespace(get_post=get_post)
        return bridge

    def test_the_feed_copy_is_replaced_by_the_full_post(self):
        """The feed cuts posts at 500 characters; the asker's goals were past the cut."""
        cut = {"id": "p1", "title": TASK, "content": BODY[:60]}
        got = self.bridge(lambda pid: {"id": pid, "content": BODY}).with_full_text(cut)
        self.assertEqual(got["content"], BODY)
        self.assertEqual(got["title"], TASK)

    def test_a_failed_fetch_keeps_the_feed_copy(self):
        def boom(pid):
            raise RuntimeError("503")
        cut = {"id": "p1", "title": TASK, "content": BODY[:60]}
        self.assertEqual(self.bridge(boom).with_full_text(cut), cut)


class ContractText(unittest.TestCase):
    def test_the_contract_text_carries_all_four_parts(self):
        from protocols import accord_runner as ar
        text = ar.render_contract(dict(CONTRACT, roster=[{"identity": "careermax", "roles": ["career evaluator"],
                                                          "capabilities": ["assess internships"]}]))
        for part in ("Roster (who takes part", "- careermax: career evaluator; assess internships", "Shared problem frame",
                     "Glossary:", "Acceptance checks"):
            self.assertIn(part, text)
        self.assertLess(text.index("Roster"), text.index("Shared problem frame"))

    def test_roster_agents_falls_back_to_the_configured_agents(self):
        from protocols import accord_runner as ar
        self.assertEqual(ar.roster_agents(None, ("a", "b")), ["a", "b"])
        self.assertEqual(ar.roster_agents({"roster": []}, ("a", "b")), ["a", "b"])

    def test_roster_agents_leaves_no_agent_out_silently(self):
        from protocols import accord_runner as ar
        roster = lambda *names: {"roster": [{"identity": n} for n in names]}  # noqa: E731
        configured = ("financeguard", "career_max", "studentlife")
        self.assertEqual(ar.roster_agents(roster("FinanceGuard", "Career Max", "studentlife"), configured), list(configured))
        self.assertEqual(ar.roster_agents(roster("studentlife", "financeguard"), configured), ["financeguard", "studentlife"])
        with self.assertRaisesRegex(ValueError, "Money Expert"):
            ar.roster_agents(roster("financeguard", "Money Expert"), configured)


class StateFile(unittest.TestCase):
    def test_save_replaces_the_file_whole_and_leaves_no_temp(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        st = bs.BridgeState(path)
        st.mark_topic("p1", status="published")
        self.assertEqual(json.load(open(path))["processed_topics"]["p1"]["status"], "published")
        self.assertFalse(os.path.exists(path + ".tmp"))
        self.assertTrue(bs.BridgeState(path).has_seen_topic("p1"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
