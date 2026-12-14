"""The ACCORD participant side of the ioc_protocol plugin (accord.py): which handler text each request's prompt
carries, and how a request is answered (the delivery line and envelope added by code, a reply with no JSON object
refused and asked again). No Hermes, no network, no LLM. Run from phase3-ioc-protocol/direct/:

    python3 hermes/tests/test_accord.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "ioc_protocol"))
os.environ.setdefault("ACCORD_VENDOR_DIR", os.path.join(V3, "vendor", "accord"))

import accord  # noqa: E402
from replies import extract_json  # noqa: E402

DELIVERY = '<accord-delivery state="s1" check="abc123"></accord-delivery>'
REQUEST = f"{DELIVERY}\n\nCONVENE_REQUEST\nTASK: choose a school"
ENVELOPE = f'<accord-request to="careermax" id="convene:careermax:0">\n{REQUEST}\n</accord-request>'
ANSWER = {"agent": "careermax", "roles": ["careers"], "capabilities": ["placement data"], "access_scopes": ["careers"],
          "holdings_summary": "internship outcomes"}


class Model:
    """Replies from a list, in order, and records each prompt and chat."""

    def __init__(self, replies):
        self.replies, self.prompts, self.chats = list(replies), [], []

    async def __call__(self, prompt, chat):
        self.prompts.append(prompt)
        self.chats.append(chat)
        return self.replies.pop(0)


class Bus:
    def __init__(self):
        self.texts = []

    async def __call__(self, text):
        self.texts.append(text)


class Answer(unittest.TestCase):
    def answer(self, replies):
        model, bus = Model(replies), Bus()
        req = accord.parse_request(ENVELOPE, "careermax")
        sent = asyncio.run(accord.answer("careermax", *req, ask=model, broadcast=bus))
        return sent, model, bus

    def test_the_reply_carries_the_envelope_the_delivery_line_and_the_json(self):
        sent, model, bus = self.answer(["Sure:\n```json\n" + json.dumps(ANSWER) + "\n```"])
        self.assertTrue(sent)
        self.assertEqual(len(bus.texts), 1)
        reply = bus.texts[0]
        self.assertTrue(reply.startswith('<accord-reply from="careermax" id="convene:careermax:0">\n' + DELIVERY + "\n\n"))
        self.assertEqual(extract_json(reply), ANSWER)
        self.assertEqual(model.chats, ["accord-s1"])          # one conversation per ACCORD run

    def test_a_reply_without_json_is_refused_and_asked_again(self):
        sent, model, bus = self.answer(["Happy to help!", json.dumps(ANSWER)])
        self.assertTrue(sent)
        self.assertTrue(model.prompts[1].startswith("refused: your reply had no JSON object"))
        self.assertIn("CONVENE_REQUEST", model.prompts[1])
        self.assertEqual(len(bus.texts), 1)

    def test_it_gives_up_after_three_replies_without_json(self):
        sent, model, bus = self.answer(["no", "still no", "never"])
        self.assertFalse(sent)
        self.assertEqual(len(model.prompts), 3)
        self.assertEqual(bus.texts, [])

    def test_only_requests_addressed_to_this_agent_are_taken(self):
        self.assertIsNotNone(accord.parse_request(ENVELOPE, "careermax"))
        self.assertIsNone(accord.parse_request(ENVELOPE, "studentlife"))
        self.assertIsNone(accord.parse_request("<concord-delivery seq=\"1\"></concord-delivery>", "careermax"))


class Prompts(unittest.TestCase):
    def test_only_the_matching_handler_is_given(self):
        """Each request gets the skill's shared sections and its own handler only. The EXECUTION_REQUEST handler,
        which this deployment never sends, documents the `LOCKED_INTENT_CONTRACT:` marker; pasted into every
        prompt it made SCOPE's AccordRelayedValid read the documentation as a malformed relayed contract."""
        phases = ("CONVENE_REQUEST", "FRAME_REQUEST", "GROUND_REQUEST", "CLARIFY_REQUEST", "VERIFY_REQUEST")
        for phase in phases:
            prompt = accord.build_prompt("a", f"<accord-delivery state=\"s\" check=\"c\"></accord-delivery>\n\n{phase}\nTASK: x")
            self.assertIn(f"## Handler: {phase}", prompt, phase)
            for other in phases + ("EXECUTION_REQUEST",):
                if other != phase:
                    self.assertNotIn(f"## Handler: {other}", prompt, (phase, other))
            self.assertNotIn("LOCKED_INTENT_CONTRACT", prompt, phase)
            self.assertIn("## MANDATORY OVERRIDE", prompt, phase)
            self.assertIn("## Rules", prompt, phase)

    def test_frame_guidance_only_on_frame_requests(self):
        self.assertIn("Frame guidance", accord.build_prompt("a", "FRAME_REQUEST\nTASK: x"))
        self.assertNotIn("Frame guidance", accord.build_prompt("a", "VERIFY_REQUEST\nTASK: x"))

    def test_ground_guidance_only_on_ground_requests_and_rejects_not_applicable(self):
        """The merge no longer filters a 'not applicable' unit out, so the model is told not to answer that way."""
        prompt = accord.build_prompt("a", "GROUND_REQUEST\nTASK: x")
        self.assertIn("Ground guidance", prompt)
        self.assertIn("not applicable", prompt)              # the guidance names the exact phrase to avoid
        self.assertNotIn("Ground guidance", accord.build_prompt("a", "VERIFY_REQUEST\nTASK: x"))
        self.assertNotIn("Ground guidance", accord.build_prompt("a", "CLARIFY_REQUEST\nTASK: x"))


class Replies(unittest.TestCase):
    def test_extract_json_finds_the_first_object_in_prose_or_a_fence(self):
        self.assertEqual(extract_json('Here: ```json\n{"a": 1}\n``` and {"b": 2}'), {"a": 1})
        self.assertEqual(extract_json('a list [1] then {"x": {"y": 2}}'), {"x": {"y": 2}})
        self.assertIsNone(extract_json("no object { here"))
        self.assertIsNone(extract_json(""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
