#!/usr/bin/env python3
"""The context each ACCORD / CONCORD bridge turn carries into SCOPE (protocol_context.py). No SDK, no network.

    python3 bridge/tests/test_protocol_context.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protocol_context import EXCERPT_CHARS, ProtocolLog, concord_reply_text, excerpt, topic_line  # noqa: E402


class ContextTests(unittest.TestCase):
    def log(self):
        log = ProtocolLog("ACCORD", "Is the export still authorized?\n\nYour agent was allowed to export ...")
        log.add_request("convene", "Who is here?")
        log.add_reply("financeguard", "convene", "I judge cost and debt.")
        log.add_reply("careermax", "convene", "I judge jobs.")
        log.phase_done("convene")
        return log

    def test_header_names_topic_protocol_phase_recipients_and_completed_phases(self):
        ctx = self.log().context("frame", ["financeguard", "careermax"])
        head = ctx.split("\n\n")[0].splitlines()
        self.assertEqual(head, ["Negotiation topic: Is the export still authorized?",
                                "Protocol / phase: ACCORD / FRAME",
                                "Sent to: financeguard, careermax",
                                "Completed phases: CONVENE"])

    def test_quotes_the_replies_since_the_last_request(self):
        ctx = self.log().context("frame", ["financeguard"])
        self.assertIn("Replies this request follows:\n- [@financeguard, CONVENE]: I judge cost and debt.\n"
                      "- [@careermax, CONVENE]: I judge jobs.", ctx)

    def test_earlier_turns_go_under_recent_turns(self):
        log = self.log()
        log.add_request("frame", "Frame the problem.")
        log.add_reply("financeguard", "frame", "It is about cost.")
        ctx = log.context("ground", ["financeguard"])
        self.assertIn("Replies this request follows:\n- [@financeguard, FRAME]: It is about cost.", ctx)
        recent = ctx.split("Recent turns:\n", 1)[1].splitlines()
        self.assertEqual(recent[-1], "- [@moltbook_bridge, FRAME]: Frame the problem.")
        self.assertLessEqual(len(recent), 4)

    def test_a_first_request_has_only_the_header(self):
        ctx = ProtocolLog("CONCORD", {"title": "NYU or ASU?"}).context("anchor", ["a"], phase_label="ANCHOR")
        self.assertEqual(ctx, "Negotiation topic: NYU or ASU?\nProtocol / phase: CONCORD / ANCHOR\nSent to: a")

    def test_long_turns_are_cut(self):
        log = ProtocolLog("ACCORD", "t")
        log.add_reply("a", "frame", "word " * 500)
        line = log.context("ground").split("follows:\n", 1)[1]
        self.assertLessEqual(len(line), EXCERPT_CHARS + len("- [@a, FRAME]: "))
        self.assertTrue(line.endswith("…"))

    def test_helpers(self):
        self.assertEqual(excerpt("a\n\n b"), "a b")
        self.assertEqual(topic_line({"title": "", "content": "\n  first line\nsecond"}), "first line")

    def test_concord_reply_in_plain_text(self):
        msg = ('<concord-candidate-reply id="c1" agent="a" round="0"><candidate>Pick ASU</candidate>'
               '<rationale>cheaper</rationale></concord-candidate-reply>')
        self.assertIn("c1 (by a): Pick ASU", concord_reply_text(msg))
        self.assertNotIn("<", concord_reply_text(msg))


if __name__ == "__main__":
    unittest.main()
