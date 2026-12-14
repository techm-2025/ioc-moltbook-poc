#!/usr/bin/env python3
"""Offline test of the per-post topic frame (bridge/topic_frame.py) and of the bridge handing it to both protocols:

* a usable answer becomes the frame, minus any key term the post does not contain or that is a figure;
* a failed call or an unusable answer falls back to the fixed values, and says why;
* TOPIC_FRAMING=fixed never calls the LLM;
* `_negotiate` gives ACCORD and CONCORD the frame's values and records the frame in the payload.

No LLM, bus or Moltbook call is made.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_topic_frame.py
"""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
import topic_frame as tf  # noqa: E402

TITLE = "State University or City College for computer science?"
BODY = ("My daughter got into State University ($24,000 per year) and City College ($18,000 per year). State places 80% "
        "of CS students in internships, City 55%. She wants to stay within 2 hours of home and graduate with under "
        "$40,000 of debt.")
GOOD = {
    "key_terms": ["internships", "debt", "scholarship renewal"],
    "required_knowledge": ["the yearly cost of each school", "internship placement rates", "travel time from home"],
    "objective_clauses": ["total debt under $40,000", "within 2 hours of home"],
    "x_reject": "She graduates with more than $40,000 of debt and no internship.",
    "x_ideal": "She graduates under $40,000 of debt with a CS internship, close to home.",
}
CFG = bs.BridgeConfig(moltbook_api_key="k")


def asker(reply):
    calls = []

    def ask(system, user):
        calls.append(user)
        if isinstance(reply, Exception):
            raise reply
        return reply
    return ask, calls


class Frame(unittest.TestCase):
    def test_a_usable_answer_becomes_the_frame_without_terms_the_post_lacks(self):
        ask, calls = asker("Here you go: " + json.dumps(GOOD))
        f = tf.frame_topic(TITLE, BODY, CFG, ask)
        self.assertEqual(f.source, "post")
        self.assertEqual(f.key_terms, ("internships", "debt"))
        self.assertEqual(f.dropped_terms, ("scholarship renewal",))
        self.assertEqual(f.x_reject, GOOD["x_reject"])
        self.assertEqual(f.objective_clauses, tuple(GOOD["objective_clauses"]))
        self.assertIn(BODY, calls[0])

    def test_a_term_must_occur_as_a_whole_word(self):
        reply = dict(GOOD, key_terms=["intern", "City College"])
        self.assertEqual(tf.frame_topic(TITLE, BODY, CFG, asker(json.dumps(reply))[0]).key_terms, ("City College",))

    def test_figures_are_never_key_terms(self):
        reply = dict(GOOD, key_terms=["$24,000", "80%", "2 hours", "internships"])
        f = tf.frame_topic(TITLE, BODY, CFG, asker(json.dumps(reply))[0])
        self.assertEqual(f.key_terms, ("internships",))
        self.assertEqual(f.dropped_terms, ("$24,000", "80%", "2 hours"))

    def test_unusable_answers_fall_back_to_the_fixed_values_and_say_why(self):
        for reply, why in ((RuntimeError("401 Unauthorized"), "401"),
                           ("I cannot help with that.", "no JSON object"),
                           (json.dumps(dict(GOOD, key_terms=["scholarship renewal"])), "none of the key terms"),
                           (json.dumps(dict(GOOD, required_knowledge=["only one"])), "required_knowledge"),
                           (json.dumps(dict(GOOD, x_ideal=GOOD["x_reject"])), "the same"),
                           (json.dumps({k: v for k, v in GOOD.items() if k != "x_ideal"}), "x_ideal")):
            f = tf.frame_topic(TITLE, BODY, CFG, asker(reply)[0])
            self.assertEqual(f.source, "fixed", why)
            self.assertEqual(f.key_terms, CFG.accord_key_terms)
            self.assertEqual(f.x_reject, CFG.concord_x_reject)
            self.assertIn(why, f.note)

    def test_fixed_mode_and_an_empty_post_never_call_the_llm(self):
        ask, calls = asker(json.dumps(GOOD))
        self.assertEqual(tf.frame_topic(TITLE, BODY, bs.BridgeConfig(moltbook_api_key="k", topic_framing="fixed"),
                                        ask).source, "fixed")
        self.assertEqual(tf.frame_topic(TITLE, "  ", CFG, ask).source, "fixed")
        self.assertEqual(calls, [])

    def test_render_says_where_the_values_came_from(self):
        self.assertIn("from the post", tf.render(tf.frame_topic(TITLE, BODY, CFG, asker(json.dumps(GOOD))[0])))
        self.assertIn("FIXED values (no LLM to ask)", tf.render(tf.frame_topic(TITLE, BODY, CFG, None)))


class BridgeUsesTheFrame(unittest.TestCase):
    def test_both_protocols_get_the_frame(self):
        for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", ""), ("BUS_URL", "http://bus.invalid"),
                     ("ACCORD_ENABLED", "1"), ("BRIDGE_STATE_PATH", os.path.join(tempfile.mkdtemp(), "s.json"))):
            os.environ[k] = v
        bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        os.environ["ACCORD_ENABLED"] = ""
        self.assertIsNone(bridge.frame_ask)                      # no key: no LLM to ask
        bridge.frame_ask = asker(json.dumps(GOOD))[0]
        seen = {}

        def accord_run(context, terms, knowledge, clauses):
            seen["accord"] = (terms, knowledge, clauses)
            return {"status": "locked", "contract": {}}

        def concord_run(topic, context, x_reject, x_ideal, params=None, on_started=None):
            seen["concord"] = (x_reject, x_ideal)
            return {"status": "session_complete", "messages": []}
        bridge.accord = SimpleNamespace(run=accord_run, announce=None)
        bridge.concord = SimpleNamespace(run=concord_run, announce=None)
        bs.render_contract = lambda contract: ""
        payload = bridge._negotiate({"id": "p1", "title": TITLE, "content": BODY})
        self.assertEqual(seen["accord"], (("internships", "debt"), tuple(GOOD["required_knowledge"]),
                                          tuple(GOOD["objective_clauses"])))
        self.assertEqual(seen["concord"], (GOOD["x_reject"], GOOD["x_ideal"]))
        self.assertEqual(payload["topic_frame"]["source"], "post")


class FullText(unittest.TestCase):
    def bridge(self, get_post):
        for k, v in (("MOLTBOOK_API_KEY", "test-key"), ("LITELLM_API_KEY", ""), ("BUS_URL", "http://bus.invalid"),
                     ("BRIDGE_STATE_PATH", os.path.join(tempfile.mkdtemp(), "s.json"))):
            os.environ[k] = v
        bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        bridge.moltbook = SimpleNamespace(get_post=get_post)
        return bridge

    def test_the_feed_copy_is_replaced_by_the_full_post(self):
        """The feed cuts posts at 500 characters; the asker's goals were past the cut."""
        cut = {"id": "p1", "title": TITLE, "content": BODY[:60]}
        got = self.bridge(lambda pid: {"id": pid, "content": BODY}).with_full_text(cut)
        self.assertEqual(got["content"], BODY)
        self.assertEqual(got["title"], TITLE)

    def test_a_failed_fetch_keeps_the_feed_copy(self):
        def boom(pid):
            raise RuntimeError("503")
        cut = {"id": "p1", "title": TITLE, "content": BODY[:60]}
        self.assertEqual(self.bridge(boom).with_full_text(cut), cut)


if __name__ == "__main__":
    unittest.main(verbosity=2)
