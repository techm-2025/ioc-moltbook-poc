"""Offline test of the five Python scripts in scripts/: settings, what goes to SCOPE, what is saved, and that agents never stay up.

    uv run bridge/tests/test_steps.py
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DIRECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DIRECT / "scripts"))
import common  # noqa: E402
import compare_failures  # noqa: E402
import conversation  # noqa: E402
import create_agents  # noqa: E402
import extract_failures  # noqa: E402
import ingest_thread  # noqa: E402
import run_conversation  # noqa: E402
from simulator.personas import persona_service  # noqa: E402
from tracing import scope_ingest, scope_trigger  # noqa: E402

THREAD = {"post": {"id": "p", "title": "T", "content": "B", "author": "bob", "created_at": "2026-01-01T00:00:00Z"},
          "comments": [{"id": f"c{i}", "parent_id": "p", "author": a, "content": "x", "created_at": f"2026-01-01T00:0{i + 1}:00Z"}
                       for i, a in enumerate(("carol", "bob", "carol", "bob"))]}
FAILURES = [{"code": "CE-1", "confidence": "high", "agent": "bob"}, {"code": "CE-1", "confidence": "low", "agent": "bob"},
            {"code": "DC-3", "confidence": "high", "agent": "carol"}]


class Steps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for target, name, value in ((common, "DIRECT", self.root), (common, "ENV_FILE", self.root / ".env")):
            self.patch(target, name, value)
        env = mock.patch.dict(os.environ, SCOPE_API_URL="http://scope", OTLP_HTTP_ENDPOINT="http://x")
        env.start()
        self.addCleanup(env.stop)

    def patch(self, target, name, *value, **kw):
        p = mock.patch.object(target, name, *value, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def save(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return path

    def quiet(self, call, *args, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = call(*args, **kw)
        return result, out.getvalue()

    def script(self, module, *args):
        with mock.patch.object(sys, "argv", ["x", *map(str, args)]):
            return self.quiet(module.main)[1]

    # --- common ---

    def test_the_settings(self):
        self.save("scope/deploy/docker-compose/.env", "SCOPE_PORT=8088    # taken\n")
        self.save(".env", 'SCOPE_DIR=scope\nOTLP_HTTP_ENDPOINT=http://host.docker.internal:4318\nA="two # words"  # note\nB=   # empty\nC=$(touch ran)\n')
        with mock.patch.dict(os.environ, A="shell"):
            del os.environ["SCOPE_API_URL"]
            _, out = self.quiet(common.load_env)
            got = {k: os.environ[k] for k in ("A", "B", "C", "SCOPE_API_URL", "OTLP_HTTP_ENDPOINT", "OBSERVE_RECORD_DIR")}
            with mock.patch.object(common.subprocess, "run") as run:
                common.compose("up")
            self.assertNotIn("A", run.call_args.kwargs["env"])   # so that Compose takes .env's value
        self.assertEqual(got, {"A": "two # words", "B": "", "C": "$(touch ran)", "SCOPE_API_URL": "http://localhost:8088",
                               "OTLP_HTTP_ENDPOINT": "http://localhost:4318", "OBSERVE_RECORD_DIR": str(self.root / "traces")})
        self.assertIn("your shell also sets A", out)

    def test_the_pins_are_those_of_the_images(self):
        pins = lambda *files: set(re.findall(r"^[\s\"]*([\w-]+==[\d.]+)", "\n".join((DIRECT / f).read_text() for f in files), re.M))
        self.assertLessEqual(pins("bridge/requirements.txt", "bus/requirements.txt"), pins("pyproject.toml"))

    # --- the steps ---

    def test_create_agents(self):
        main = self.patch(persona_service, "main")
        self.save(".env", "BASE_LLM_KEY=k\nBASE_LLM_URL=http://host.docker.internal:4000/v1\n")
        with mock.patch.dict(os.environ):
            self.script(create_agents, "t.json", "--scope-session", "app_" + "1234abcd-1234-1234-1234-1234567890ab", "--scenario", "s")
            self.assertEqual((os.environ["LITELLM_URL"], os.environ["LITELLM_API_KEY"]), ("http://localhost:4000/v1", "k"))
        self.assertEqual(main.call_args.args[0], ["create", "--thread", "t.json", "--scope-session", "1234abcd-1234-1234-1234-1234567890ab",
                                                  "--scenario", "s", "--root", str(self.root)])
        self.script(create_agents, "--render", "s", "--force")
        self.assertEqual(main.call_args.args[0], ["render", "--scenario", "s", "--force", "--root", str(self.root)])
        for wrong in ((), ("t.json",), ("t.json", "f.json", "--scope-session", "s"), ("--render", "s", "--split", "f"), ("--split", "f", "--scenario", "s")):
            with self.assertRaises(SystemExit):
                self.script(create_agents, *wrong)

    def test_ingest(self):
        self.patch(common, "scope_ready")
        sent = self.patch(scope_ingest, "ingest_moltbook_post", return_value="moltbook-original_s-1")
        live = self.patch(conversation, "send", return_value="s-2")
        file = self.save("thread.json", THREAD)
        self.assertEqual(self.quiet(ingest_thread.ingest, file)[0], "moltbook-original_s-1")
        self.assertIsNone(self.quiet(ingest_thread.ingest, file, dry_run=True)[0])
        self.assertEqual((sent.call_count, live.call_count), (1, 0))
        self.save("run/bus.json", [])   # a live run: what each agent had read is in bus.json
        self.assertEqual(self.quiet(ingest_thread.ingest, self.save("run/conversation.json", THREAD))[0], "moltbook-skills_s-2")
        sent.return_value = None
        with self.assertRaisesRegex(RuntimeError, "nothing sent"):
            ingest_thread.ingest(file)

    def test_extract(self):
        self.patch(common, "scope_ready")
        self.patch(scope_trigger, "find_worker_containers", return_value=["w"])
        self.patch(persona_service, "scope_failures", return_value=FAILURES)
        fetch = self.patch(scope_trigger, "api_fetcher", return_value=lambda: {"sessionId": "s-1"})
        wait = self.patch(scope_trigger, "await_verdict", return_value=("done", {}))
        os.environ["SCOPE_MODEL"] = "m"
        self.save("traces/app_s-1/bridge.jsonl", '{"attributes":[{"key":"moltbook.post.id","value":{"stringValue":"p1"}}]}')
        got = json.loads(self.quiet(extract_failures.extract, "app_s-1")[0].read_text())
        self.assertEqual(got, {"post_id": "p1", "model": "m", "application": "app", "session": "s-1", "total": 3, "by_confidence": {"high": 2, "low": 1},
                               "by_code": {"CE-1": {"high": 1, "low": 1}, "DC-3": {"high": 1}}, "failures": FAILURES})
        wait.return_value = ("error", "SCOPE broke")
        (self.root / "cognitive_failures/app_s-1.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "SCOPE broke"):
            self.quiet(extract_failures.extract, "app_s-1")
        self.assertFalse(list((self.root / "cognitive_failures").iterdir()))
        fetch.return_value = lambda: None
        with self.assertRaisesRegex(ValueError, "not in SCOPE"):
            self.quiet(extract_failures.extract, "app_s-1", wait=False)

    def test_compare(self):
        a, b = self.save("a.json", {"failures": FAILURES}), self.save("b.json", {"failures": FAILURES[:1]})
        self.assertTrue(self.script(compare_failures, a, a).endswith("\nMATCH\n"))
        out = self.script(compare_failures, a, b, b)
        self.assertRegex(out, r"CE-1 +2 \(1 high\) +1 \(1 high\) +1 \(1 high\)\nDC-3 +1 \(1 high\) +0 \(0 high\)")
        self.assertTrue(out.endswith("\nNO MATCH\n"))

    def test_agents_do_not_stay_up(self):
        for name in ("bob", "carol"):
            self.save(f"agents/hermes/{name}/SOUL.md", "x")
        file = self.save("thread.json", THREAD)
        docker = self.patch(run_conversation, "docker", return_value="")
        self.patch(run_conversation, "wait_connected")
        self.patch(run_conversation.time, "sleep")
        self.patch(run_conversation.signal, "signal")
        up = self.patch(common, "compose")
        talk = self.patch(conversation, "converse")
        self.quiet(run_conversation.hold, file)
        self.assertEqual([c.args[4:] for c in up.call_args_list], [("up", "-d", "bus", "ui", "bob", "carol"), ("rm", "-sf", "bob", "carol")])
        for error in (RuntimeError, KeyboardInterrupt):
            talk.side_effect = error
            with self.assertRaises(error), mock.patch.object(run_conversation, "datetime") as now:
                now.now.return_value.__format__ = lambda *_: error.__name__
                self.quiet(run_conversation.hold, file)
            self.assertEqual(up.call_args.args[4:], ("stop", "bob", "carol"))
        docker.return_value = "ioc_direct_bus\nioc_direct_spoke_x\n"
        up.reset_mock()
        with self.assertRaisesRegex(ValueError, "down.sh --keep-scope.*ioc_direct_spoke_x"):
            run_conversation.hold(file)
        up.assert_not_called()

    def test_an_old_connection_does_not_count(self):
        self.patch(run_conversation.time, "sleep")
        answers = {"inspect": "2026-12-01T10:00:00.1Z", "exec": "2026-12-01 09:59:59,1 x\n"}
        self.patch(run_conversation, "docker", side_effect=lambda cmd, *a: answers[cmd])
        with self.assertRaisesRegex(RuntimeError, "did not connect"):
            run_conversation.wait_connected("bob", 2)
        answers["exec"] += "2026-12-01 10:00:09,1 x\n"
        run_conversation.wait_connected("bob", 1)


if __name__ == "__main__":
    unittest.main()
