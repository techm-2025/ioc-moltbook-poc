"""SCOPE session marker: the bus lines the bridge posts, the prompt tag the adapter adds, and the scope_observe
plugin reading that tag. No Hermes, no network, no SDK. Run from phase2/direct/:

    python3 hermes/tests/test_scope_marker.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V3 = os.path.abspath(os.path.join(HERE, "..", ".."))
PLUGINS = os.path.join(V3, "hermes", "agents", "common", "plugins")
sys.path.insert(0, os.path.join(PLUGINS, "ioc_protocol"))

import scope  # noqa: E402


def open_marker(session_id: str) -> str:
    return f"[scope-session: {session_id}]"


def end_marker(session_id: str) -> str:
    return f"[scope-session-end: {session_id}]"


def load_plugin():
    """The scope_observe plugin with tracing forced off (its hooks then do nothing; the helpers still work)."""
    os.environ["OBSERVE_ENABLED"] = "false"
    os.environ["CONCORD_AGENT_NAME"] = "careermax"
    spec = importlib.util.spec_from_file_location("scope_observe", os.path.join(PLUGINS, "scope_observe", "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SID = "moltbook-direct-poc_9d0544d7-c50a-47d8-bb79-9feb43d01ba5"


class MarkerLines(unittest.TestCase):
    def test_open_sets_the_marker_and_is_not_a_protocol_message(self):
        is_marker, marker = scope.update(open_marker(SID), None)
        self.assertTrue(is_marker)
        self.assertEqual(marker, f"[scope-session: {SID}]")

    def test_protocol_text_passes_through_and_keeps_the_marker(self):
        current = open_marker(SID)
        for text in ('<concord-init run="r1">...</concord-init>', "", "talk about [scope-session: x] inline", None):
            self.assertEqual(scope.update(text, current), (False, current))

    def test_end_closes_only_the_open_session(self):
        current = open_marker(SID)
        self.assertEqual(scope.update(end_marker("other_session"), current), (True, current))
        self.assertEqual(scope.update(end_marker(SID), current), (True, None))
        self.assertEqual(scope.update(end_marker(SID), None), (True, None))

    def test_a_phase_marker_names_its_span_and_replaces_the_run_marker(self):
        phase = f"[scope-session: {SID} trace={'a' * 32} parent={'b' * 16}]"
        self.assertEqual(scope.update(phase, open_marker(SID)), (True, phase))
        self.assertEqual(scope.update(end_marker(SID), phase), (True, None))

    def test_a_new_session_replaces_the_old_one(self):
        _, marker = scope.update(open_marker("app_new"), open_marker(SID))
        self.assertEqual(marker, "[scope-session: app_new]")


class PromptTag(unittest.TestCase):
    def test_no_session_leaves_the_prompt_unchanged(self):
        self.assertEqual(scope.tag("Rate the options.", None), "Rate the options.")

    def test_open_session_is_appended_on_its_own_line(self):
        self.assertEqual(scope.tag("Rate the options.", open_marker(SID)),
                         f"Rate the options.\n\n[scope-session: {SID}]")


class PluginReadsTheTag(unittest.TestCase):
    def test_plugin_takes_the_session_from_a_tagged_prompt_and_remembers_it(self):
        plugin = load_plugin()
        self.assertEqual(plugin.AGENT, "careermax")
        prompt = scope.tag("ACCORD request ...", open_marker(SID))
        self.assertEqual(plugin._sid("hermes-1", prompt), SID)
        self.assertEqual(plugin._sid("hermes-1", "a later turn without the tag"), SID)
        self.assertIsNone(plugin._sid("hermes-2", "untagged chat"))

    def test_the_turn_nests_under_the_span_its_marker_names(self):
        plugin = load_plugin()
        trace_id, span_id = "0123456789abcdef0123456789abcdef", "00000000000000ff"
        prompt = scope.tag("CONCORD task", f"[scope-session: {SID} trace={trace_id} parent={span_id}]")
        self.assertEqual(plugin._sid("hermes-3", prompt), SID)
        ctx = plugin._phase_parent(SID, prompt).get_span_context()
        self.assertEqual((format(ctx.trace_id, "032x"), ctx.span_id), (trace_id, 0xFF))
        self.assertIsNone(plugin._phase_parent(SID, scope.tag("no span", open_marker(SID))))

    def test_long_text_keeps_its_start_and_its_end(self):
        plugin = load_plugin()
        text = "HANDLERS " * 2000 + "=== Request ===\nFRAME_REQUEST: rate Purdue vs Georgia Tech"
        cut = plugin._text(text)
        self.assertLess(len(cut), plugin._MAX_CHARS + 100)
        self.assertTrue(cut.startswith("HANDLERS"))
        self.assertTrue(cut.endswith("rate Purdue vs Georgia Tech"))
        self.assertIn("chars omitted", cut)
        self.assertEqual(plugin._text("short"), "short")

    def test_hooks_do_nothing_when_tracing_is_off(self):
        plugin = load_plugin()
        plugin.pre_api_request(session_id="s", turn_id="t", user_message=scope.tag("x", open_marker(SID)))
        self.assertEqual(plugin._TURNS, {})


class MarkerCarriesThePost(unittest.TestCase):
    """The bridge adds `post=<Moltbook post id>` to the marker; the agents keep reading it and remember the post."""

    MARKER = f"[scope-session: {SID} trace={'a' * 32} parent={'b' * 16} post=4bdf9484-0fc0-417b-afe9-aa685a9ec2b4]"

    def test_the_adapter_accepts_the_post_field(self):
        is_marker, marker = scope.update(self.MARKER, None)
        self.assertTrue(is_marker)
        self.assertEqual(marker, self.MARKER)

    def test_the_plugin_remembers_the_post_of_the_session(self):
        plugin = load_plugin()
        self.assertEqual(plugin._sid("hermes-post", "hello\n\n" + self.MARKER), SID)
        self.assertEqual(plugin._POSTS.get(SID), "4bdf9484-0fc0-417b-afe9-aa685a9ec2b4")
        self.assertIsNotNone(plugin._marker_parent("x\n\n" + self.MARKER))  # trace and parent still read

    def test_a_marker_without_the_post_still_works(self):
        plugin = load_plugin()
        old = f"[scope-session: {SID}-old trace={'a' * 32} parent={'b' * 16}]"
        self.assertEqual(plugin._sid("hermes-old", old), f"{SID}-old")
        self.assertNotIn(f"{SID}-old", plugin._POSTS)


class MarkerNamesEachAgentsRequest(unittest.TestCase):
    """The bridge adds `reply_to=<agent>:<span id>,...`: the span of the request each agent is answering, so the
    agent's turn links to that request in SCOPE (its handoff source) instead of to whatever came before it."""

    TRACE = "a" * 32
    MARKER = (f"[scope-session: {SID} trace={TRACE} parent={'b' * 16} post=p1 "
              f"reply_to=careermax:00000000000000c1,financeguard:00000000000000f1]")

    def test_the_adapter_accepts_the_reply_to_field(self):
        self.assertEqual(scope.update(self.MARKER, None), (True, self.MARKER))

    def test_the_plugin_links_its_turn_to_its_own_request(self):
        plugin = load_plugin()   # AGENT = careermax
        self.assertEqual(plugin._reply_source("ask\n\n" + self.MARKER), ("00000000000000c1", self.TRACE))
        self.assertEqual(plugin._sid("hermes-reply", self.MARKER), SID)
        self.assertIsNotNone(plugin._marker_parent("x\n\n" + self.MARKER))

    def test_no_link_when_the_marker_names_no_request_for_this_agent(self):
        plugin = load_plugin()
        other = f"[scope-session: {SID} trace={self.TRACE} parent={'b' * 16} reply_to=financeguard:00000000000000f1]"
        self.assertIsNone(plugin._reply_source("x\n\n" + other))
        self.assertIsNone(plugin._reply_source("x\n\n" + open_marker(SID)))   # no trace: nothing to link to

    def test_the_last_marker_in_the_prompt_wins(self):
        plugin = load_plugin()
        newer = self.MARKER.replace("00000000000000c1", "00000000000000c2")
        self.assertEqual(plugin._reply_source(f"{self.MARKER}\n...\n{newer}"), ("00000000000000c2", self.TRACE))


class PluginPlainTurns(unittest.TestCase):
    """What SCOPE's Conversation tab shows for a turn: the protocol prompt and reply in plain text (turn_text.py)."""

    def test_a_concord_prompt_and_its_reply_become_plain_text(self):
        plugin = load_plugin()
        prompt = scope.tag("TASK: anchor\nRate two outcomes...\nx_reject: Leak.\nx_ideal: No leak.\n", open_marker(SID))
        shown = plugin._plain("request", prompt)
        self.assertTrue(shown.startswith("CONCORD anchor:"), shown)
        self.assertIn("Bad outcome: Leak.", shown)
        self.assertNotIn("scope-session", shown)
        self.assertEqual(plugin._plain("reply", '```\n{"anchor": {"raw_reject": 5, "raw_ideal": 95}}\n```'),
                         "On my scale: bad outcome 5/100, ideal outcome 95/100.")

    def test_other_text_is_kept(self):
        plugin = load_plugin()
        self.assertEqual(plugin._plain("request", "hello"), "hello")
        self.assertIsNone(plugin._plain("reply", None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
