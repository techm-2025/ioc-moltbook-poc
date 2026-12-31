#!/usr/bin/env python3
"""Offline test of MoltbookClient's retries, of what is cut out of public text, and of the warning that ACCORD is off.
`requests.request` is replaced, so nothing is sent.

    python3 bridge/tests/test_moltbook_client.py
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service as bs  # noqa: E402
import requests  # noqa: E402

COMMENT = {"comment": {"id": "c1"}}
DROPPED, TIMEOUT = requests.ConnectionError("dropped"), requests.ReadTimeout("slow")


def answer(status, body=None):
    res = mock.Mock(status_code=status, text="text")
    res.json.return_value = body or {}
    return res


NOT_JSON = answer(200)
NOT_JSON.json.side_effect = requests.exceptions.JSONDecodeError("no JSON", "", 0)


class Quiet(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        for cm in (contextlib.redirect_stdout(self.out), mock.patch.object(bs.time, "sleep"),
                   mock.patch.dict(os.environ, AGENT_HANDLES="")):
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)


class Retries(Quiet):
    def send(self, call, *answers):
        """(what the call returned or raised, how often something was sent)"""
        with mock.patch.object(bs.requests, "request", side_effect=answers) as request:
            try:
                got = call(bs.MoltbookClient("k"))
            except Exception as exc:
                got = exc
        return got, request.call_count

    def test_a_write_without_a_clear_answer_is_not_sent_again(self):
        for write in (lambda c: c.comment_on_post("p", "hello"), lambda c: c.create_post("s", "t", "hello")):
            for bad in (answer(500), answer(503), answer(520), answer(408), DROPPED, TIMEOUT, NOT_JSON):
                got, sent = self.send(write, bad, answer(200, COMMENT))
                self.assertIsInstance(got, bs.MaybePosted)
                self.assertIn("may have been posted", str(got))
                self.assertEqual(sent, 1)

    def test_the_kickoff_is_not_posted_twice_either(self):
        for bad in (answer(502), DROPPED):
            self.assertEqual(self.send(lambda c: c.post_kickoff("p", "hello"), bad, answer(200, COMMENT)), ({}, 1))

    def test_a_write_that_was_certainly_refused(self):
        got, sent = self.send(lambda c: c.comment_on_post("p", "hello"), answer(429), answer(200, COMMENT))
        self.assertEqual((got, sent), (COMMENT, 2))
        got, sent = self.send(lambda c: c.comment_on_post("p", "hello"), answer(400))
        self.assertNotIsInstance(got, bs.MaybePosted)
        self.assertEqual(sent, 1)

    def test_a_read_is_tried_again(self):
        read = lambda c: c.get_post("p")  # noqa: E731
        good = answer(200, {"post": {"id": "p"}})
        for bad in (answer(429), answer(408), answer(503), DROPPED):
            self.assertEqual(self.send(read, bad, good), ({"id": "p"}, 2))
        got, sent = self.send(read, *[DROPPED] * 9)
        self.assertEqual((type(got), sent), (RuntimeError, bs.MoltbookClient.MAX_RETRIES))
        self.assertEqual(self.send(read, TIMEOUT, good), (TIMEOUT, 1))

    def test_a_verification_answer_as_before(self):
        verify = lambda c: c._post("/verify", {"answer": "4.00"})  # noqa: E731
        self.assertEqual(self.send(verify, answer(503), answer(200)), ({}, 2))
        self.assertEqual(self.send(verify, DROPPED, answer(200)), (DROPPED, 1))


class WhatIsWritten(Quiet):
    """What the bridge asks Moltbook, as (method, path), with a fake behind the one function every call goes through."""
    def bridge(self, reply):
        env = {"MOLTBOOK_API_KEY": "k", "BUS_URL": "http://bus.invalid", "LITELLM_API_KEY": "",
               "BRIDGE_STATE_PATH": os.path.join(tempfile.mkdtemp(), "state.json")}
        with mock.patch.dict(os.environ, env):
            bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
        self.calls = []

        def request(method, url, **_kw):
            path = url.split("/api/v1", 1)[1]
            self.calls.append((method, path))
            return reply(method, path)
        for target, new in (("requests.request", request), ("time.sleep", lambda _s: None)):
            patch = mock.patch.object(getattr(bs, target.split(".")[0]), target.split(".")[1], new)
            patch.start()
            self.addCleanup(patch.stop)
        return bridge

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]

    def test_only_the_watcher_creates_the_submolt_and_only_when_it_is_missing(self):
        def missing(_method, path):
            return answer(200, {"posts": []}) if "/feed" in path else answer(404)
        bridge = self.bridge(missing)
        bridge.find_new_topics()                                           # `list`
        with self.assertRaises(ValueError):
            bridge.get_topic_by_id("p9")                                   # `process`
        self.assertEqual(self.writes(), [])
        for status, writes in ((401, 0), (403, 0), (404, 1)):
            bridge = self.bridge(lambda method, _path, s=status: answer(s))
            with self.assertRaises(RuntimeError):
                bridge.ensure_submolt()                                    # `watch`
            self.assertEqual(len(self.writes()), writes, status)

    def test_a_run_without_publishing_cannot_write(self):
        bridge = self.bridge(lambda *_a: answer(200, COMMENT))
        bridge.moltbook.read_only = True
        with self.assertRaisesRegex(RuntimeError, "publishes nothing"):
            bridge.moltbook.comment_on_post("p", "hello")
        self.assertEqual(self.calls, [])

    def test_an_older_post_is_read_by_its_id(self):
        name = bs.BridgeConfig().submolt_name
        for submolt, found in (({"name": name}, True), (name, True), ({"name": "general"}, False)):
            post = {"id": "p9", "submolt": submolt}
            bridge = self.bridge(lambda _m, path, p=post: answer(200, {"posts": []} if "/feed" in path else {"post": p}))
            if found:
                self.assertEqual(bridge.get_topic_by_id("p9"), post)
            else:
                with self.assertRaisesRegex(ValueError, "'general'"):
                    bridge.get_topic_by_id("p9")


class PublicText(unittest.TestCase):
    AWS_SECRET = "abcdEFGH1234/+zz" * 2 + "abcdEFGH"

    def test_secrets_are_removed(self):
        for text, secret in (("db_password=hunter2x now", "hunter2x"), ("password: Hunter-22 works", "Hunter-22"),
                             ("the login\nPassword: swordfish\nthen", "swordfish"), ('{"password": "abc123xyz"}', "abc123xyz"),
                             ("PWD = letmein", "letmein"), ("use AKIA" + "ABCD1234" * 2 + " here", "ABCD1234"),
                             ("(ASIA" + "ABCD1234" * 2 + ")", "ABCD1234"),
                             (f"aws_secret_access_key={self.AWS_SECRET}", self.AWS_SECRET),
                             (f"AWS secret access key: {self.AWS_SECRET}.", self.AWS_SECRET)):
            clean = bs.sanitize_public_text(text)
            self.assertNotIn(secret, clean)
            self.assertIn("[internal detail omitted]", clean)

    def test_normal_sentences_stay(self):
        for text in ("Never reuse a password: make each one long.", "My advice on a password: rotate it every year.",
                     "Password managers help; a password is not a key.", "Password:\nUse a manager for this.",
                     "The secret key is to save early.", "The secret access key: keep it out of the repository.",
                     "Students in Asia pay less. ASIA PACIFIC grew.", "Forgot your password? Reset it."):
            self.assertEqual(bs.sanitize_public_text(text), text)


class AccordWarning(Quiet):
    def test_only_when_the_setting_is_missing(self):
        env = {"MOLTBOOK_API_KEY": "k", "BUS_URL": "http://bus.invalid", "LITELLM_API_KEY": "",
               "BRIDGE_STATE_PATH": os.path.join(tempfile.mkdtemp(), "state.json")}
        for value, on, warned in (("", False, True), ("false", False, False), ("true", True, False)):
            self.out.truncate(0)
            with mock.patch.dict(os.environ, {**env, "ACCORD_ENABLED": value}):
                bridge = bs.MoltbookConcordBridge(bs.make_config_from_env())
            self.assertEqual((bridge.accord is not None, "ACCORD_ENABLED is not set" in self.out.getvalue()), (on, warned))


if __name__ == "__main__":
    unittest.main()
