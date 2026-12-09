"""Offline tests: which part of the summariser model's reply is taken as its JSON answer (no LLM, no network).

    python3 bridge/tests/test_summariser_message.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from summariser_module import _json_from_message  # noqa: E402

ANSWER = {"consensus_outcome": "Choose X.", "agent_comments": [{"agent": "financeguard", "comment": "ok"}]}


def reply(content=None, reasoning=None):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning"] = reasoning
    return {"choices": [{"index": 0, "finish_reason": "stop", "message": message}]}


class JsonFromMessage(unittest.TestCase):
    def test_content_is_used(self):
        self.assertEqual(_json_from_message(reply(content=json.dumps(ANSWER), reasoning="thinking...")), ANSWER)

    def test_content_wins_over_reasoning(self):
        other = dict(ANSWER, consensus_outcome="From reasoning.")
        got = _json_from_message(reply(content=json.dumps(ANSWER), reasoning=json.dumps(other)))
        self.assertEqual(got["consensus_outcome"], "Choose X.")

    def test_null_content_falls_back_to_json_in_reasoning(self):
        # As StreamLake returned it for DeepSeek on OpenRouter: content null, the answer in `reasoning`.
        self.assertEqual(_json_from_message(reply(content=None, reasoning=json.dumps(ANSWER, indent=2))), ANSWER)

    def test_plain_thinking_in_reasoning_is_not_an_answer(self):
        with self.assertRaisesRegex(ValueError, "content is empty"):
            _json_from_message(reply(content=None, reasoning="Let me weigh the costs first."))

    def test_other_json_in_reasoning_is_not_an_answer(self):
        with self.assertRaisesRegex(ValueError, "content is empty"):
            _json_from_message(reply(content="", reasoning='{"draft": true}'))

    def test_no_reasoning(self):
        with self.assertRaisesRegex(ValueError, "content is empty"):
            _json_from_message(reply(content=None))


if __name__ == "__main__":
    unittest.main()
