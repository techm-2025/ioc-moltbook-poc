"""`ReceiverNode`: a CONCORD participant driven by the real, vendored concord-receiver 0.2.0 script, with a fake
`ask` (the model) and a fake `broadcast` (the bus). Both sides of the CONCORD wire are the actual vendored script
(not mocked); only the model is scripted.

No Hermes, no network. Run from phase3-ioc-protocol/direct/hermes/:

    python3 -m unittest tests.test_receiver02 -v
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(V3, "vendor"))  # ioc_concord 0.1.0, imported by node.py (ANSWER_FORMATS, extract_json)
sys.path.insert(0, os.path.join(V3, "hermes", "agents", "common", "plugins", "concord_room"))

from receiver02 import ReceiverNode  # noqa: E402

SCRIPT_PATH = os.path.join(V3, "vendor", "concord-0.2", "concord-receiver", "scripts", "concord_receiver.py")
FIXTURES = Path(V3) / "bridge" / "tests" / "fixtures" / "concord02"


def _bus_block(fixture_name: str) -> str:
    """The content of the `--- to:` block in a Task 4 initiator-output fixture: what actually lands on the bus
    for the agents named on that line (the runner strips the `STATUS:`/`NEXT:`/`--- to:` lines before posting;
    see `bridge/tests/test_concord_script_runner.py::ParseOutputTests`)."""
    text = (FIXTURES / fixture_name).read_text()
    _, _, rest = text.partition("\n")       # drop "STATUS: SEND"
    _, _, rest = rest.partition("\n")       # drop the "NEXT: ..." line
    _, _, rest = rest.partition("\n")       # drop "--- to: a, b"
    return rest.strip()


ANCHOR_MESSAGE = _bus_block("handle_send_anchor.txt")


class FakeAsk:
    """Records every prompt it is given and returns the next reply off a fixed list (the last one repeats)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self.run_ids = []

    async def __call__(self, prompt: str, run_id: str) -> str:
        self.prompts.append(prompt)
        self.run_ids.append(run_id)
        idx = min(len(self.prompts) - 1, len(self.replies) - 1)
        return self.replies[idx]


class FakeBroadcast:
    def __init__(self):
        self.texts = []

    async def __call__(self, text: str) -> None:
        self.texts.append(text)


class ReceiverNodeTests(unittest.IsolatedAsyncioTestCase):
    def _state_dir(self) -> str:
        tmp = tempfile.mkdtemp(prefix="receiver02-test-")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        return tmp

    def _node(self, me: str, ask, broadcast) -> ReceiverNode:
        return ReceiverNode(me, broadcast=broadcast, ask=ask, script_path=SCRIPT_PATH, state_dir=self._state_dir())

    async def test_anchor_request_answered(self):
        ask = FakeAsk(['{"anchor": {"raw_reject": 10, "raw_ideal": 95}}'])
        broadcast = FakeBroadcast()
        node = self._node("a", ask, broadcast)

        await node.on_message(ANCHOR_MESSAGE, "bridge")

        self.assertEqual(len(ask.prompts), 1)
        self.assertEqual(len(broadcast.texts), 1)
        self.assertTrue(broadcast.texts[0].strip().startswith("<concord-anchor-reply"),
                        broadcast.texts[0])

    async def test_prompt_asks_for_json_not_the_scripts_command_line(self):
        # The 0.2 script ends each task with "Answer by running: python3 <this script> ... answer --reject N ...".
        # The model must not see that (it ran a code tool and replied with the tool's text): the prompt carries the
        # same answer as the JSON object `answer` accepts, and a refusal of a non-JSON reply is rewritten likewise.
        ask = FakeAsk(["STATUS: SEND 0 100", '{"anchor": {"raw_reject": 10, "raw_ideal": 95}}'])
        broadcast = FakeBroadcast()
        node = self._node("a", ask, broadcast)

        await node.on_message(ANCHOR_MESSAGE, "bridge")

        self.assertEqual(len(ask.prompts), 2, ask.prompts)
        for prompt in ask.prompts:
            self.assertNotIn("python3 <this script>", prompt)
            self.assertIn('{"anchor": {"raw_reject": N, "raw_ideal": N}}', prompt)
        self.assertIn("could not be read", ask.prompts[1])
        self.assertEqual(len(broadcast.texts), 1)
        self.assertTrue(broadcast.texts[0].strip().startswith("<concord-anchor-reply"), broadcast.texts[0])

    async def test_refused_answer_retried_with_reason(self):
        # The first anchor rating is outside the agent's own 0-100 scale: the script refuses it and asks again,
        # this time with its refusal text ahead of the same task; the second, valid, rating is then sent.
        ask = FakeAsk([
            '{"anchor": {"raw_reject": -5, "raw_ideal": 150}}',
            '{"anchor": {"raw_reject": 10, "raw_ideal": 95}}',
        ])
        broadcast = FakeBroadcast()
        node = self._node("a", ask, broadcast)

        await node.on_message(ANCHOR_MESSAGE, "bridge")

        self.assertEqual(len(ask.prompts), 2, ask.prompts)
        self.assertIn("outside the 0-100 scale", ask.prompts[1])
        self.assertIn("Your answer was not usable", ask.prompts[1])
        self.assertEqual(len(broadcast.texts), 1)
        self.assertTrue(broadcast.texts[0].strip().startswith("<concord-anchor-reply"), broadcast.texts[0])

    async def test_exhausted_retries_then_irrelevant_messages_are_ignored(self):
        # The model's answer is never usable (an anchor outside 0-100, every time): the task is refused
        # MAX_ANSWER_ATTEMPTS times in a row and the node gives up -- the task is still due in the script's own
        # state, since nothing was ever successfully recorded for it. A later message that carries no CONCORD
        # document at all (plain chat, another agent's ACCORD request) must not be mistaken for a fresh ask
        # about that still-due task: the script's own `handle` falls back to re-printing it verbatim on such a
        # message (see `cmd_observe`'s `not DOC_RE.search(text)` branch), which is exactly what must never reach
        # the model or the bus again.
        ask = FakeAsk(['{"anchor": {"raw_reject": -5, "raw_ideal": 150}}'])
        broadcast = FakeBroadcast()
        node = self._node("a", ask, broadcast)

        await node.on_message(ANCHOR_MESSAGE, "bridge")

        self.assertEqual(len(ask.prompts), 3, ask.prompts)   # MAX_ANSWER_ATTEMPTS: gave up, nothing usable sent
        self.assertEqual(broadcast.texts, [])

        accord_envelope = (
            '<accord-request to="b" id="convene:b:0">\n'
            '<accord-delivery state="s1" check="abc123"></accord-delivery>\n\n'
            "CONVENE_REQUEST: state what you know about the plan.\n"
            "</accord-request>"
        )
        await node.on_message("hey, how is the run going so far?", "bridge")
        await node.on_message(accord_envelope, "bridge")

        self.assertEqual(len(ask.prompts), 3, "an irrelevant message must never trigger another ask")
        self.assertEqual(broadcast.texts, [])

    async def test_non_concord_text_ignored(self):
        ask = FakeAsk(["should never be called"])
        broadcast = FakeBroadcast()
        node = self._node("a", ask, broadcast)

        scope_marker = "[scope-session: 9d0544d7-c50a-47d8-bb79-9feb43d01ba5]"
        accord_envelope = (
            '<accord-request to="b" id="convene:b:0">\n'
            '<accord-delivery state="s1" check="abc123"></accord-delivery>\n\n'
            "CONVENE_REQUEST: state what you know about the plan.\n"
            "</accord-request>"
        )
        plain_chat = "hey, how is the run going so far?"

        for text in (scope_marker, accord_envelope, plain_chat):
            await node.on_message(text, "bridge")

        self.assertEqual(ask.prompts, [])
        self.assertEqual(broadcast.texts, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
