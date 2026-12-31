#!/usr/bin/env python3
"""Offline test of the agents' side of the SCOPE marker. Nothing is sent anywhere.

1. mycelium/scope.py: the memory key per task, finding the marker in `mycelium memory get` output, tagging a prompt.
2. The mycelium-room adapter appends the task's marker to every wake of that task (Hermes' gateway modules and the
   `mycelium` CLI are stubbed), and leaves the wake alone when tracing is off or no marker is saved.
3. scope_observe: a turn whose prompt carries `[scope-session: .. trace=.. parent=.. post=..]` becomes an agent span
   in that session, under that parent, with `moltbook.post.id`, plain-text input and output, and the conductor's step.
   Needs opentelemetry-sdk (in the agent image); spans go to an in-memory exporter.

    docker exec -i ioc-protocol-hermes-financeguard python3 - < agents/tests/test_scope_marker.py
"""
import asyncio
import importlib.util
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else ""
ROOTS = [os.path.join(HERE, "..", "hermes", "common", "plugins"), "/opt/agent-def/common/plugins"]
PLUGINS = next(p for p in ROOTS if p and os.path.isdir(p))
FAILS = []

SID = "moltbook-mycelium-poc_9f1c"
TRACE = "3618bde98923331540ed97d1c3bdc930"
PARENT = "dad182d100c7fb31"
MARKER = f"[scope-session: {SID} trace={TRACE} parent={PARENT} post=abc-123]"


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- 1. scope.py
scope = load("scope", os.path.join(PLUGINS, "mycelium", "scope.py"))
check("memory key drops the board prefix", scope.memory_key("work/k7q2zp-nyu-vs-asu") == "scope/k7q2zp-nyu-vs-asu")
check("memory key of a bare slug", scope.memory_key("k7q2zp") == "scope/k7q2zp")
check("marker found inside JSON output", scope.find_marker('{"key": "scope/x", "value": "%s"}' % MARKER) == MARKER)
check("the last marker wins", scope.find_marker(f"[scope-session: old] text {MARKER}") == MARKER)
check("no marker -> None", scope.find_marker("Not found") is None)
check("tag appends on its own line", scope.tag("Rate the options.", MARKER) == f"Rate the options.\n\n{MARKER}")
check("tag does not repeat a trailing marker", scope.tag(f"x\n\n{MARKER}", MARKER) == f"x\n\n{MARKER}")
check("tag without a marker is a no-op", scope.tag("x", None) == "x")

# ---------------------------------------------------------------- 2. the adapter
gateway = types.ModuleType("gateway")
config = types.ModuleType("gateway.config")
platforms = types.ModuleType("gateway.platforms")
base = types.ModuleType("gateway.platforms.base")


class _Base:
    def __init__(self, *a, **k):
        pass


class _Event:
    def __init__(self, **kw):
        self.__dict__.update(kw)


config.Platform, config.PlatformConfig = object, object
base.BasePlatformAdapter, base.MessageEvent, base.SendResult = _Base, _Event, _Event
base.MessageType = types.SimpleNamespace(TEXT="text")
sys.modules.update({"gateway": gateway, "gateway.config": config, "gateway.platforms": platforms,
                    "gateway.platforms.base": base})
load("answered", os.path.join(PLUGINS, "mycelium", "answered.py"))
adapter_mod = load("mycelium_adapter_under_test", os.path.join(PLUGINS, "mycelium", "adapter.py"))


class _Proc:
    def __init__(self, out, code=0):
        self._out, self.returncode = out, code

    async def communicate(self):
        return self._out.encode(), b""


def dispatch(memory_out, code=0, env=None, task="work/k7q2zp-nyu"):
    """Run one wake through _dispatch; return (the prompt handed to Hermes, the CLI calls made)."""
    calls, seen = [], []

    async def fake_exec(*cmd, **kw):
        calls.append(cmd)
        return _Proc(memory_out, code)

    adapter_mod.asyncio.create_subprocess_exec = fake_exec
    a = adapter_mod.MyceliumRoomAdapter.__new__(adapter_mod.MyceliumRoomAdapter)
    a.build_source = lambda **kw: kw

    async def handle(event):
        seen.append(event.text)

    a.handle_message = handle
    rh = types.SimpleNamespace(room="moltbook-mycelium-demo", handle="financeguard")
    saved = {k: os.environ.get(k) for k in ("OTLP_HTTP_ENDPOINT", "OBSERVE_ENABLED")}
    for k in saved:
        os.environ.pop(k, None)
    os.environ.update(env or {"OBSERVE_ENABLED": "true"})
    try:
        asyncio.run(a._dispatch(rh, {"digest": "│ concord · score · turn 3 of 7\nRate the options.", "task": task}))
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return (seen[0] if seen else None), calls


prompt, calls = dispatch('{"value": "%s"}' % MARKER)
check("adapter: the task's marker is appended", prompt is not None and prompt.endswith(MARKER), prompt)
check("adapter: reads scope/<slug> from the room",
      calls and list(calls[0][:4]) == ["mycelium", "memory", "get", "scope/k7q2zp-nyu"] and "moltbook-mycelium-demo" in calls[0],
      calls)
prompt, _ = dispatch("Not found", code=1)
check("adapter: no saved marker -> wake unchanged", prompt == "│ concord · score · turn 3 of 7\nRate the options.", prompt)
prompt, calls = dispatch('{"value": "%s"}' % MARKER, env={"OBSERVE_ENABLED": "false"})
check("adapter: tracing off -> no lookup, wake unchanged", not calls and MARKER not in (prompt or ""), (prompt, calls))
prompt, calls = dispatch('{"value": "%s"}' % MARKER, task="")
check("adapter: a wake outside a task is left alone", not calls and MARKER not in (prompt or ""), (prompt, calls))

# ---------------------------------------------------------------- 3. scope_observe spans
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
except ImportError:
    print("SKIP  scope_observe spans: opentelemetry-sdk is not installed here")
else:
    plugin = load("scope_observe_under_test", os.path.join(PLUGINS, "scope_observe", "__init__.py"))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    plugin._STATE.update(tried=True, ready=True, tracer=provider.get_tracer("test"), trace=trace,
                         wrapper=types.SimpleNamespace(flush=lambda: None))
    wake = f"│ concord · score · turn 3 of 7 · financeguard\nRate the options.\n\n{MARKER}"
    plugin.pre_api_request(session_id="h1", turn_id="t1", api_request_id="r1", user_message=wake,
                           request_messages=[{"role": "user", "content": wake}], model="gemini", started_at=1000.0)
    plugin.post_api_request(api_request_id="r1", usage={"prompt_tokens": 10, "output_tokens": 2},
                            assistant_message="ok", started_at=1000.0, ended_at=1001.0)
    plugin.post_llm_call(turn_id="t1", assistant_response='{"scores": [{"id": "opt-a", "raw": 70}]}')
    spans = {s.name: s for s in exporter.get_finished_spans()}
    agent = spans.get(f"{plugin.AGENT}.agent")
    check("plugin: an agent span and a chat span", agent is not None and "gemini.chat" in spans, list(spans))
    if agent is not None:
        a = agent.attributes
        check("plugin: in the bridge's session", a.get("session.id") == SID, dict(a))
        check("plugin: carries the post id", a.get("moltbook.post.id") == "abc-123", dict(a))
        check("plugin: under the marker's parent span",
              agent.parent is not None and format(agent.parent.span_id, "016x") == PARENT
              and format(agent.context.trace_id, "032x") == TRACE, agent.parent)
        check("plugin: the conductor's step recorded",
              a.get("ioc.protocol") == "concord" and a.get("ioc.protocol.step") == "score", dict(a))
        check("plugin: input is plain text, no marker", "scope-session" not in a.get("ioa_observe.entity.input", "x"),
              a.get("ioa_observe.entity.input"))
        check("plugin: output rendered from JSON", a.get("ioa_observe.entity.output", "").startswith("Ratings:"),
              a.get("ioa_observe.entity.output"))
        check("plugin: chat span carries the post id too",
              spans["gemini.chat"].attributes.get("moltbook.post.id") == "abc-123")

    # a reply that only calls a tool reads as text, not as the response object's repr
    class _Fn:
        name, arguments = "terminal", '{"command": "mycelium respond --body hi"}'

    class _Call:
        function = _Fn()

    class _Reply:
        content, tool_calls = None, [_Call()]

        def __repr__(self):
            return "NormalizedResponse(content=None, tool_calls=[...])"

    plugin.pre_api_request(session_id="h1", turn_id="t2", api_request_id="r2", user_message=wake,
                           request_messages=[], model="gemini", started_at=1002.0)
    plugin.post_api_request(api_request_id="r2", usage={}, assistant_message=_Reply(), started_at=1002.0, ended_at=1003.0)
    chats = [s for s in exporter.get_finished_spans() if s.name == "gemini.chat"]
    out = chats[-1].attributes.get("gen_ai.output.messages", "") if chats else ""
    check("plugin: a tool-call reply reads as text",
          out == 'Tool call: terminal {"command": "mycelium respond --body hi"}', out)
    check("plugin: a content reply unchanged", plugin._reply_text(types.SimpleNamespace(content="ok")) == "ok")

print("ok" if not FAILS else f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
