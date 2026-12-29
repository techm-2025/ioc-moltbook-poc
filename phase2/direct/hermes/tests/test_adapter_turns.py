"""The ioc-protocol adapter takes each prompt's answer from that prompt's own Hermes turn, and routes each bus
message to the protocol it belongs to.

Needs Hermes itself (the adapter subclasses its platform adapter), so it runs inside an agent container, which has
the plugin source mounted at /opt/agent-def (from the `direct` folder):

    docker compose exec -T financeguard /opt/hermes/.venv/bin/python - < hermes/tests/test_adapter_turns.py

Hermes is simulated by
`FakeHermes.handle_message`: one turn at a time per chat, each turn bracketed by `on_processing_start` /
`on_processing_complete`, with whatever messages the test scripts sent in between, as the gateway does.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

for path in ("/opt/agent-def/common/plugins", os.path.join(os.path.dirname(globals().get("__file__", ".")), "..", "agents", "common", "plugins")):
    if os.path.isdir(os.path.join(path, "ioc_protocol")):
        sys.path.insert(0, path)
        break

from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platforms.event import ProcessingOutcome  # noqa: E402

from ioc_protocol.adapter import PLATFORM_NAME, IocProtocolAdapter  # noqa: E402
from ioc_protocol.replies import extract_json  # noqa: E402

Platform._add_pseudo_member(PLATFORM_NAME)       # what Hermes does once the plugin has registered its platform

ANSWER = json.dumps({"agent": "financeguard", "atoms": []})


class FakeHermes(IocProtocolAdapter):
    """Runs each prompt as one turn, in arrival order, sending what `script(prompt)` says."""

    def __init__(self, script, ask_timeout=5):
        super().__init__(PlatformConfig(enabled=True, extra={"bus_url": "http://bus", "agent": "financeguard",
                                                            "ask_timeout": ask_timeout}))
        self.script, self._queue = script, asyncio.Lock()

    async def handle_message(self, event):
        asyncio.get_running_loop().create_task(self._turn(event))

    async def _turn(self, event):
        async with self._queue:                                    # Hermes runs one turn of a chat at a time
            await self.on_processing_start(event)
            for item in self.script(event.text):
                if isinstance(item, (int, float)):
                    await asyncio.sleep(item)
                else:
                    text, meta = item if isinstance(item, tuple) else (item, None)
                    await self.send(event.source.chat_id, text, metadata=meta)
            await self.on_processing_complete(event, ProcessingOutcome.SUCCESS)


def run(coro):
    return asyncio.run(coro)


class AdapterTurns(unittest.TestCase):
    def test_a_notice_before_the_answer_is_not_the_answer(self):
        hermes = FakeHermes(lambda p: ["Working on it", ANSWER])
        self.assertEqual(run(hermes._ask("p1", "run")), ANSWER)

    def test_a_late_notice_is_not_the_answer_either(self):
        hermes = FakeHermes(lambda p: [ANSWER, "turn finished"])
        self.assertEqual(run(hermes._ask("p1", "run")), ANSWER)

    def test_a_turn_without_json_returns_its_last_text_so_the_node_asks_again(self):
        hermes = FakeHermes(lambda p: ["Working on it", "runaway repetition loop"])
        self.assertEqual(run(hermes._ask("p1", "run")), "runaway repetition loop")

    def test_each_prompt_gets_its_own_reply_in_order(self):
        """Each prompt gets the answer to its own turn, asked the way ACCORD and CONCORD ask: a reply with no
        JSON is refused and the same prompt asked again."""
        hermes = FakeHermes(lambda p: (["new session notice", 0.15] if p == "convene" else [0.02]) + [json.dumps({"to": p})])

        async def ask_like_the_protocols(prompt):
            for _ in range(3):
                reply = await hermes._ask(prompt, "run")
                if extract_json(reply) is not None:
                    return extract_json(reply)["to"]
            return None

        async def go():
            return [await ask_like_the_protocols(p) for p in ("convene", "frame", "ground", "verify")]
        self.assertEqual(run(go()), ["convene", "frame", "ground", "verify"])

    def test_the_reply_of_a_timed_out_turn_never_reaches_the_next_prompt(self):
        hermes = FakeHermes(lambda p: [0.35, json.dumps({"to": p})] if p == "slow" else [json.dumps({"to": p})],
                            ask_timeout=0.25)

        async def go():
            first = await hermes._ask("slow", "run")
            second = await hermes._ask("next", "run")
            return first, second
        first, second = run(go())
        self.assertEqual(first, "")
        self.assertEqual(json.loads(second), {"to": "next"})
        self.assertEqual(hermes._turns, {})                          # the late turn's record was cleaned up

    def test_a_mid_turn_status_message_is_ignored_even_with_json(self):
        hermes = FakeHermes(lambda p: [('{"status": "thinking"}', {"_interim_send": True}), ANSWER])
        self.assertEqual(run(hermes._ask("p1", "run")), ANSWER)

    def test_a_message_outside_any_turn_is_dropped(self):
        hermes = FakeHermes(lambda p: [ANSWER])

        async def go():
            await hermes.send("concord:run:financeguard", '{"stray": true}')
            return await hermes._ask("p1", "run")
        self.assertEqual(run(go()), ANSWER)


class Routing(unittest.TestCase):
    """ACCORD requests addressed to this agent go to accord.answer, CONCORD documents to the CONCORD participant,
    and nothing else reaches either."""

    def route(self, *texts):
        hermes = FakeHermes(lambda p: [json.dumps({"agent": "financeguard", "roles": ["cost"]})])
        seen = {"concord": [], "posted": []}

        class Concord:
            async def on_message(self, text, sender):
                seen["concord"].append(text)

        async def post(text):
            seen["posted"].append(text)

        hermes._concord, hermes._post = Concord(), post

        async def go():
            for t in texts:
                await hermes._on_bus_message(t, "bridge")
            await asyncio.gather(*list(hermes._accord_tasks))
        run(go())
        return seen

    def test_an_accord_request_for_this_agent_is_answered(self):
        req = ('<accord-request to="financeguard" id="convene:financeguard:0">\n'
               '<accord-delivery state="s1" check="c1"></accord-delivery>\n\nCONVENE_REQUEST\nTASK: x\n</accord-request>')
        os.environ.setdefault("ACCORD_VENDOR_DIR", "/opt/vendor/accord")
        seen = self.route(req)
        self.assertEqual(seen["concord"], [])
        self.assertEqual(len(seen["posted"]), 1)
        self.assertTrue(seen["posted"][0].startswith('<accord-reply from="financeguard" id="convene:financeguard:0">'))

    def test_concord_documents_go_to_concord_and_the_rest_nowhere(self):
        delivery = '<concord-delivery seq="1" state="s1"></concord-delivery>'
        other = ('<accord-request to="careermax" id="convene:careermax:0">\n'
                 '<accord-delivery state="s1" check="c1"></accord-delivery>\n\nCONVENE_REQUEST\n</accord-request>')
        seen = self.route(delivery, other, "plain chat")
        self.assertEqual(seen["concord"], [delivery])
        self.assertEqual(seen["posted"], [])


class Skill(unittest.TestCase):
    """An agent with a skill of its own has it before the first prompt of each conversation, and an agent whose
    skill Hermes cannot load does not start. That the model receives it can only be seen in a recorded request
    (HERMES_DUMP_REQUESTS=1)."""

    def connect(self, view, make=("any-name",), payload=({"name": "any-name", "content": "THE SKILL"}, None, "any-name")):
        hermes = FakeHermes(lambda p: [ANSWER])
        with tempfile.TemporaryDirectory() as tmp:
            hermes._skills_dir, hermes._store_dir = tmp, os.path.join(tmp, "concord")
            for name in make:
                os.makedirs(os.path.join(tmp, name))
                with open(os.path.join(tmp, name, "SKILL.md"), "w") as fh:
                    fh.write("x")
            hermes._subscribe = lambda: asyncio.sleep(0)

            async def go():
                up = await hermes.connect()
                seen, handle = [], hermes.handle_message

                async def handle_and_note(event):
                    seen.append((event.text.count("THE SKILL"), event.text.endswith(("p1", "p2", "p3"))))
                    await handle(event)
                hermes.handle_message = handle_and_note
                if up:
                    await hermes._ask("p1", "run")
                    await hermes._ask("p2", "run")
                    await hermes._ask("p3", "another run")
                    await hermes.disconnect()
                return up, seen
            with mock.patch("tools.skills_tool.skill_view", lambda name: json.dumps(view)), \
                    mock.patch("agent.skill_commands._load_skill_payload", lambda name, **kw: payload), \
                    mock.patch("ioc_protocol.adapter.default_script_path", lambda: "unused"):
                return run(go())

    def test_the_skill_is_before_the_first_prompt_of_each_conversation(self):
        self.assertEqual(self.connect({"success": True}), (True, [(1, True), (0, True), (1, True)]))

    def test_no_prompt_is_sent_when_the_skill_does_not_load_later(self):
        with self.assertRaisesRegex(RuntimeError, "did not load the skill"):
            self.connect({"success": True}, payload=None)

    def test_an_agent_without_a_skill_runs_as_before(self):
        self.assertEqual(self.connect({"success": False}, make=()), (True, [(0, True)] * 3))

    def test_a_skill_that_does_not_load_stops_the_agent(self):
        self.assertEqual(self.connect({"success": False, "error": "gone"}), (False, []))

    def test_two_skills_stop_the_agent(self):
        self.assertEqual(self.connect({"success": True}, make=("a", "b")), (False, []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
