"""Tests for skill_calls.py: `run_skill_script` runs `[python, script_path, *args]`, feeds it `stdin`, and
records exactly one `run_skill_script` tool span (observability.call_tool) around the run.

    python3 -m unittest tests.test_skill_calls -v     # from bridge/
"""
import json
import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import skill_calls  # noqa: E402
from skill_calls import ScriptRun, run_skill_script  # noqa: E402


def _write_script(tmp_dir: str, name: str, body: str) -> str:
    path = os.path.join(tmp_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return path


class FakeCallTool:
    """Stand-in for observability.call_tool: runs `fn(**inputs)` for real and records what it was asked
    to record (`name`, `inputs`, and the function's return value), exactly like the real call_tool does
    when tracing is on."""

    def __init__(self):
        self.calls = []

    def __call__(self, name, fn, **inputs):
        result = fn(**inputs)
        self.calls.append({"name": name, "inputs": inputs, "result": result})
        return result


class RunSkillScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeCallTool()
        real_call_tool = skill_calls.call_tool
        skill_calls.call_tool = self.fake
        self.addCleanup(lambda: setattr(skill_calls, "call_tool", real_call_tool))

    def _script(self, name: str, body: str) -> str:
        return _write_script(self.tmp.name, name, body)

    def test_records_one_span_with_exact_shape(self):
        script = self._script("echo.py", """\
            import sys
            sys.stdin.read()
            print("ok")
            """)

        run = run_skill_script("l9-concord-initiator", script, ["init", "--agents", "a,b"], stdin="x")

        self.assertIsInstance(run, ScriptRun)
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual(call["name"], "run_skill_script")
        self.assertEqual(call["inputs"], {
            "skill": "l9-concord-initiator",
            "script": "echo.py",
            "args": ["init", "--agents", "a,b"],
            "stdin": "x",
        })
        self.assertEqual(set(call["result"].keys()), {"exit_code", "stdout", "stderr"})

    def test_stdout_is_verbatim(self):
        text = 'Phase: Anchor\n<x a="1"/>\n'
        script = self._script("echo.py", f"""\
            import sys
            sys.stdin.read()
            sys.stdout.write({text!r})
            """)

        run = run_skill_script("l9-accord-initiator", script, [])

        self.assertEqual(run.stdout, text)
        self.assertEqual(self.fake.calls[0]["result"]["stdout"], text)

    def test_nonzero_exit_is_recorded_not_raised(self):
        script = self._script("echo.py", """\
            import sys
            sys.stdin.read()
            sys.stderr.write("bad\\n")
            sys.exit(3)
            """)

        run = run_skill_script("l9-accord-initiator", script, [])

        self.assertEqual(run, ScriptRun(3, "", "bad\n"))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.calls[0]["result"], {"exit_code": 3, "stdout": "", "stderr": "bad\n"})

    def test_large_output_not_truncated(self):
        script = self._script("echo.py", """\
            import sys
            sys.stdin.read()
            sys.stdout.write("x" * 50000)
            """)

        run = run_skill_script("l9-accord-initiator", script, [])

        self.assertEqual(len(run.stdout), 50000)
        self.assertEqual(run.stdout, "x" * 50000)
        self.assertEqual(len(self.fake.calls[0]["result"]["stdout"]), 50000)

    def test_observability_off_still_runs(self):
        def passthrough(name, fn, **inputs):  # what the real call_tool does when tracing is disabled
            return fn(**inputs)

        skill_calls.call_tool = passthrough
        script = self._script("echo.py", """\
            import sys
            sys.stdin.read()
            print("ok")
            """)

        run = run_skill_script("l9-accord-initiator", script, [])

        self.assertEqual(run, ScriptRun(0, "ok\n", ""))


class FakeSpan:
    """Stand-in for the OpenTelemetry span the real SDK would make current around this call; records
    every `set_attribute` so a test can assert the final value without the SDK installed."""

    def __init__(self):
        self.attributes = {}

    def set_attribute(self, key, value):
        self.attributes[key] = value


class SpanAttributesTest(unittest.TestCase):
    """Proves the actual span attributes SCOPE's ingestion reads: flat JSON (not the SDK's own
    {"args": [], "kwargs": {...}} shape) on both ioa_observe.entity.* and gen_ai.tool.call.*, for
    arguments and result, plus agent_id/session.id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._patch(skill_calls, "call_tool", FakeCallTool())
        self._patch(skill_calls, "is_enabled", lambda: True)
        self.span = FakeSpan()
        self._patch(skill_calls, "_current_span", lambda: self.span)
        self._patch(skill_calls, "current_session_id", lambda: "sess-123")

    def _patch(self, module, name, value):
        original = getattr(module, name)
        setattr(module, name, value)
        self.addCleanup(lambda: setattr(module, name, original))

    def test_span_attributes_are_flat_json_for_arguments_and_result(self):
        script = _write_script(self.tmp.name, "echo.py", """\
            import sys
            sys.stdin.read()
            print("ok")
            """)

        run_skill_script("l9-accord-initiator", script, ["lock"], stdin="go")

        expected_input = json.dumps({
            "skill": "l9-accord-initiator", "script": "echo.py", "args": ["lock"], "stdin": "go",
        }, ensure_ascii=False)
        expected_output = json.dumps({"exit_code": 0, "stdout": "ok\n", "stderr": ""}, ensure_ascii=False)

        self.assertEqual(self.span.attributes["ioa_observe.entity.input"], expected_input)
        self.assertEqual(self.span.attributes["gen_ai.tool.call.arguments"], expected_input)
        self.assertEqual(self.span.attributes["ioa_observe.entity.output"], expected_output)
        self.assertEqual(self.span.attributes["gen_ai.tool.call.result"], expected_output)
        self.assertEqual(self.span.attributes["agent_id"], skill_calls.INITIATOR)
        self.assertEqual(self.span.attributes["session.id"], "sess-123")
        # Every value decodes back to the flat dict the brief specifies, top-level keys included.
        self.assertEqual(json.loads(self.span.attributes["ioa_observe.entity.input"]).keys(),
                          {"skill", "script", "args", "stdin"})
        self.assertEqual(json.loads(self.span.attributes["ioa_observe.entity.output"]).keys(),
                          {"exit_code", "stdout", "stderr"})

    def test_no_span_correction_when_observability_off(self):
        skill_calls.is_enabled = lambda: False  # overrides setUp's True for this test only
        script = _write_script(self.tmp.name, "echo.py", """\
            import sys
            sys.stdin.read()
            print("ok")
            """)

        run_skill_script("l9-accord-initiator", script, [])

        self.assertEqual(self.span.attributes, {})  # _current_span() never even consulted


if __name__ == "__main__":
    unittest.main()
