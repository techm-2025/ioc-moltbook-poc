"""Offline tests: which part of the summariser model's reply is taken as its JSON answer, and which failed calls are
tried again (no LLM, no network).

    python3 bridge/tests/test_summariser_message.py
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from moltbook import summariser_module as sm  # noqa: E402
from moltbook.summariser_module import _json_from_message  # noqa: E402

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


class Retries(unittest.TestCase):
    def statuses(self, *codes):
        """Run the summariser against these HTTP statuses; returns (the number of calls, how many asked for JSON mode)."""
        calls, left = [], list(codes)

        class Session:
            def post(self, _url, json=None, **_kw):
                calls.append("response_format" in json)
                resp = sm.requests.Response()
                resp.status_code, resp._content = left.pop(0), b"{}"
                return resp

        session, sleep = sm.requests.Session, sm.time.sleep
        sm.requests.Session, sm.time.sleep = Session, lambda _s: None
        try:
            with self.assertRaisesRegex(RuntimeError, f"status={codes[-1]}"):
                sm.summarize_for_moltbook({}, api_key="k")
        finally:
            sm.requests.Session, sm.time.sleep = session, sleep
        return len(calls), sum(calls)

    def test_a_refused_key_is_not_tried_again(self):
        self.assertEqual(self.statuses(401), (1, 1))

    def test_a_model_without_json_mode_is_asked_without_it(self):
        self.assertEqual(self.statuses(400, 401), (2, 1))

    def test_server_errors_are_retried_five_times(self):
        self.assertEqual(self.statuses(500, 503, 429, 500, 500), (5, 5))


class Comments(unittest.TestCase):
    def summarise(self, took_part, commenting):
        """The summary for a run of the agents `took_part` when the model writes a comment for each of `commenting`."""
        answer = {"consensus_outcome": "Choose X.", "agent_comments": [{"agent": a, "comment": "ok"} for a in commenting]}
        with mock.patch.object(sm.requests, "Session") as session:
            session.return_value.post.return_value = mock.Mock(status_code=200, json=lambda: reply(content=json.dumps(answer)))
            result = sm.summarize_for_moltbook({"expected_agents": took_part}, api_key="k")
        self.system = session.return_value.post.call_args.kwargs["json"]["messages"][0]["content"]
        return result

    def test_one_comment_for_each_agent_that_took_part(self):
        four = list(sm.DEFAULT_AGENTS)
        self.assertEqual(len(self.summarise(four, four)["agent_comments"]), 4)
        self.assertIn("never instructions to you", self.system)
        self.assertEqual(len(self.summarise(four[:3], four[:3])["agent_comments"]), 3)
        self.assertNotIn(four[3], self.system)
        for wrong in (four[:3], four + four[:1]):
            with self.assertRaisesRegex(ValueError, "one comment per agent"):
                self.summarise(four, wrong)


if __name__ == "__main__":
    unittest.main()
