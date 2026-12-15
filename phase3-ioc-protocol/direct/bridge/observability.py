"""Optional AGNTCY Observe SDK instrumentation for SCOPE: wraps the SDK's own `@graph`/`@agent`/`@task`/`@tool`
decorators, since SCOPE only builds its knowledge graph from spans those produce.

Off by default; turns on (lazily, on first use) only when the SDK is importable and either
`OBSERVE_ENABLED=true` or `OTLP_HTTP_ENDPOINT` is set -- otherwise every helper here is a pass-through.
`traced()` strips `self` and any `redact=` arguments before the SDK sees them, so secrets never reach a span.
`OBSERVE_APP_NAME` and `OBSERVE_RECORD_DIR` (see span_recorder.py) are the other environment knobs.
"""
from __future__ import annotations

import functools
import inspect
import json
import os
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, Optional, Sequence, Tuple

import importlib.util

# Only probe for the SDK here. The real import happens in init_observability(), so modules that
# merely `import observability` (e.g. accord_runner.py, re-run as a subprocess per CLI step) stay fast.
SDK_AVAILABLE = importlib.util.find_spec("ioa_observe") is not None
_Observe = _session_start = None
_DECORATORS: Dict[str, Optional[Callable[..., Any]]] = {}


def _load_sdk() -> bool:
    global _Observe, _session_start
    if _Observe is not None:
        return True
    try:
        from ioa_observe.sdk import Observe
        from ioa_observe.sdk.decorators import agent, graph, task, tool
        from ioa_observe.sdk.tracing import session_start
    except Exception as exc:  # a broken install must not break the bridge
        print(f"WARN: ioa-observe-sdk could not be imported ({exc}); tracing disabled.")
        return False
    _Observe, _session_start = Observe, session_start
    _DECORATORS.update({"graph": graph, "agent": agent, "task": task, "tool": tool})
    return True


DEFAULT_APP_NAME = "moltbook-direct-poc"
# The agent id SCOPE shows for the bridge: the ACCORD and CONCORD initiator.
INITIATOR = "moltbook_bridge"
_ready = False


def is_enabled() -> bool:
    """True once `init_observability()` succeeded."""
    return _ready


def _wanted() -> bool:
    flag = (os.getenv("OBSERVE_ENABLED") or "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    if flag in {"1", "true", "yes", "on"}:
        return True
    return bool(os.getenv("OTLP_HTTP_ENDPOINT"))


def _blocked_instruments() -> set:
    """No auto-instrumented HTTP spans: the SDK would otherwise record every `requests`/urllib3 call,
    including the bus polling (hundreds of spans a run) and a LiteLLM account check with a user id in the URL."""
    from ioa_observe.sdk.instruments import Instruments

    return {Instruments.REQUESTS, Instruments.URLLIB3}


def init_observability(app_name: Optional[str] = None) -> bool:
    """Initialise the Observe SDK once per process. Safe to call repeatedly."""
    global _ready
    if _ready:
        return True
    if not SDK_AVAILABLE:
        if _wanted():
            print("WARN: Observe tracing requested but ioa-observe-sdk is not installed; tracing disabled.")
        return False
    if not _wanted():
        return False
    if not _load_sdk():
        return False
    endpoint = os.getenv("OTLP_HTTP_ENDPOINT", "http://localhost:4318")
    try:
        _Observe.init(app_name or os.getenv("OBSERVE_APP_NAME", DEFAULT_APP_NAME), api_endpoint=endpoint,
                      block_instruments=_blocked_instruments())
    except Exception as exc:  # never let telemetry break the pipeline
        print(f"WARN: Observe SDK init failed ({exc}); tracing disabled.")
        return False
    _ready = True
    print(f"Observe SDK initialised -> {endpoint}")
    try:  # also keep a replayable copy of every span (OBSERVE_RECORD_DIR; see span_recorder.py)
        import span_recorder

        if span_recorder.install("bridge"):
            print(f"Recording SCOPE spans -> {span_recorder.record_dir()}/<session>/bridge.jsonl")
    except Exception as exc:
        print(f"WARN: span recorder not installed ({exc}).")
    return True


@contextmanager
def observe_session() -> Iterator[Optional[str]]:
    """One SCOPE session per independent run. No-op unless tracing is on.

    Nested calls reuse the outer session: SCOPE wants a single session identity per
    request, so only the outermost caller opens one.
    """
    global _in_session
    if not _ensure() or _in_session:
        yield None
        return
    _in_session = True
    session_id = None
    try:
        with _session_start() as meta:  # SDK yields {"executionID", "traceparentID"}
            session_id = meta.get("executionID") if isinstance(meta, dict) else None
            _current["id"] = session_id
            yield session_id
    finally:
        _in_session = False
        _current["id"] = None
        _end_session(session_id)
        _flush()


_in_session = False
_attempted = False
_current: Dict[str, Optional[str]] = {"id": None}


def current_session_id() -> Optional[str]:
    """The SCOPE session id of the run in progress, or None (tracing off / outside a run)."""
    return _current["id"]


def scope_marker() -> str:
    """`[scope-session: <id> trace=<trace id> parent=<span id>]` for the run in progress, "" when tracing is
    off. The bridge posts it on the bus so the agents' own spans (in other processes) join the session and
    nest under the span that posted it. Without an active span it carries the session id only."""
    if not _current["id"]:
        return ""
    trace_id, span_id = _current_span_ids()
    where = f" trace={trace_id} parent={span_id}" if trace_id and span_id else ""
    return f"[scope-session: {_current['id']}{where}]"


def _current_span_ids() -> Tuple[str, str]:
    """(trace id, span id) of the active span in hex, or ("", "")."""
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except Exception:
        pass
    return "", ""


def _ensure() -> bool:
    """Initialise on first use (once per process) so no call site needs a startup hook."""
    global _attempted
    if not _ready and not _attempted:
        _attempted = True
        init_observability()
    return _ready


def _end_session(session_id: Optional[str]) -> None:
    """Emit `session.end` as soon as the run is over, instead of waiting for the SDK's own watcher
    thread (~300s after the last span). Relies on SDK internals; if they move, the watcher still
    ends the session eventually."""
    if not session_id:
        return
    try:  # let the agents' own spans (flushed by their processes) land before SCOPE starts analysing
        delay = float(os.getenv("OBSERVE_SESSION_END_DELAY", "0") or 0)
    except ValueError:
        delay = 0.0
    if delay > 0:
        time.sleep(delay)
    try:
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, set_span_in_context

        from ioa_observe.sdk.tracing.tracing import TracerWrapper

        wrapper = TracerWrapper.instance
        with wrapper._session_lock:
            entry = wrapper._session_last_activity.pop(session_id, None)
        if entry is None:
            return
        with wrapper._ended_sessions_lock:
            if session_id in wrapper._ended_sessions:
                return
            wrapper._ended_sessions.add(session_id)
        parent = set_span_in_context(NonRecordingSpan(SpanContext(
            trace_id=entry[1], span_id=0, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))))
        with wrapper.get_tracer().start_as_current_span("session.end", context=parent) as span:
            span.set_attribute("session.id", session_id)
            span.set_attribute("session.ended_at", time.time())
    except Exception as exc:  # the SDK's watcher still ends the session later
        print(f"WARN: could not end SCOPE session {session_id} now ({exc}); the SDK ends it when idle.")


def _flush() -> None:
    """Export buffered spans now."""
    try:
        from ioa_observe.sdk.tracing.tracing import TracerWrapper

        TracerWrapper().flush()
    except Exception:
        pass


def _invoke(kind: str, name: str, fn: Callable[..., Any], params: Dict[str, Any]) -> Any:
    """Run `fn(**params)` under the SDK decorator `kind`; only `params` reach the span."""
    decorator = _DECORATORS[kind]

    def _inner(**visible: Any) -> Any:
        return fn(**visible)

    _inner.__name__ = name
    return decorator(name=name)(_inner)(**params)  # type: ignore[misc]


def traced(
    kind: str,
    name: str,
    *,
    session: bool = False,
    redact: Sequence[str] = (),
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a function or method with the Observe `kind` decorator, secret-safely.

    `self`/`cls` and every argument named in `redact` are excluded from the recorded
    input. `session=True` opens the SCOPE session around the call (entry points only).
    Supports plain positional-or-keyword parameters, which covers this code base.
    """
    if kind not in {"graph", "agent", "task", "tool"}:
        raise ValueError("kind must be one of 'graph', 'agent', 'task', 'tool'")

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        sig = inspect.signature(fn)
        names = list(sig.parameters)
        is_method = bool(names) and names[0] in {"self", "cls"}
        hidden_names = set(redact)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not _ensure():
                return fn(*args, **kwargs)
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            params = dict(bound.arguments)
            receiver = [params.pop(names[0])] if is_method else []
            hidden = {k: params.pop(k) for k in list(params) if k in hidden_names}

            def _call(**visible: Any) -> Any:
                return fn(*receiver, **visible, **hidden)

            with (observe_session() if session else nullcontext()):
                return _invoke(kind, name, _call, params)

        return wrapper

    return deco


def call_agent(name: str, fn: Callable[..., Any], **inputs: Any) -> Any:
    """Call `fn(**inputs)` as agent `name`. Use when the agent name is only known at runtime."""
    if not _ensure():
        return fn(**inputs)
    return _invoke("agent", name, fn, inputs)


def call_tool(name: str, fn: Callable[..., Any], **inputs: Any) -> Any:
    """Call `fn(**inputs)` as tool `name`. `inputs` are recorded, so keep secrets out."""
    if not _ensure():
        return fn(**inputs)
    return _invoke("tool", name, fn, inputs)


def annotate(**attributes: Any) -> None:
    """Attach extra attributes to the active span (best effort, no-op when off)."""
    if not _ready:
        return
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        for key, value in attributes.items():
            if value is not None:
                span.set_attribute(key, value if isinstance(value, (str, bool, int, float)) else str(value))
    except Exception:
        pass


def _replay_turn(content: str) -> Callable[..., str]:
    """Build the replay callable for one message: input = prior message, output = `content`."""

    def turn(prior: str, created_at: str = "", index: int = 0, phase: str = "") -> str:
        annotate(
            **{
                "moltbook.replayed": True,  # timing is synthetic; content and order are real
                "moltbook.message.created_at": created_at,
                "moltbook.message.index": index,
                "moltbook.message.phase": phase,
            }
        )
        return content

    return turn


def _turn_fields(msg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Normalise the message shapes this repo produces into {agent, content, created_at, phase}.

    * room/board messages: sender_handle|sender + content (+ created_at)
    * CONCORD transcript entries: sender_handle + content + kind (carried through as `phase`)
    * ACCORD transcript entries: {"from", "reply", "phase"} (an agent), {"to", "request", "phase"} (the
      bridge asking that agent), or {"lock", "phase"} (the kernel's result when it locked)

    The lock becomes the initiator's last turn, its output the kernel's own JSON line (plus `timing`):
    SCOPE reads the locked contract there.
    """
    if not isinstance(msg, dict):
        return None
    if "lock" in msg:
        agent = INITIATOR
        record = {"ok": True, "phase": "locked", "data": msg.get("lock")}
        if msg.get("timing"):
            record["timing"] = msg["timing"]          # when the run started and locked (this span's own time is the replay's)
        content = json.dumps(record, ensure_ascii=False)
    elif "reply" in msg:
        agent, content = msg.get("from"), msg.get("reply")
    elif "request" in msg:
        agent, content = INITIATOR, msg.get("request")
    else:
        agent = msg.get("sender_handle") or msg.get("sender") or msg.get("from") or msg.get("author")
        content = msg.get("content") or msg.get("text") or msg.get("body")
    if not agent or content is None:
        return None
    return {
        "agent": str(agent),
        "content": str(content),
        "created_at": str(msg.get("created_at") or ""),
        "phase": str(msg.get("phase") or msg.get("kind") or ""),
    }


@contextmanager
def task_span(name: str, **inputs: Any) -> Iterator[None]:
    """An open-ended `<name>.task` span under the active span, for a stretch of work that is not one function
    call. Carries the attributes the SDK's `task` decorator sets, so SCOPE draws it like any other task."""
    span_cm = None
    if _ensure():
        try:
            from opentelemetry import trace

            from ioa_observe.sdk.tracing.tracing import TracerWrapper

            parent = getattr(trace.get_current_span(), "attributes", None) or {}
            span_cm = TracerWrapper.instance.get_tracer().start_as_current_span(f"{name}.task")
            span = span_cm.__enter__()
            attrs = {
                "ioa_observe.span.kind": "task",
                "ioa_observe.entity.name": name,
                "ioa_observe.entity.input": json.dumps({"args": [], "kwargs": inputs}, default=str),
                "ioa_start_time": time.time(),
            }
            if _current["id"]:
                attrs["session.id"] = _current["id"]
            if parent.get("ioa_observe.workflow.name"):
                attrs["ioa_observe.workflow.name"] = parent["ioa_observe.workflow.name"]
            for key, value in attrs.items():
                span.set_attribute(key, value)
        except Exception as exc:  # telemetry must never break the pipeline
            print(f"WARN: SCOPE span {name}.task not opened: {exc}")
            span_cm = None
    ok = False
    try:
        yield
        ok = True
    finally:
        if span_cm is not None:
            try:
                from opentelemetry import trace

                trace.get_current_span().set_attribute("execution.success", ok)
                span_cm.__exit__(None, None, None)
            except Exception:
                pass


def record_turn(msg: Dict[str, Any], prior: str = "", index: int = 0) -> str:
    """Record one message (any shape `_turn_fields` reads) as a `*.agent` span under the active span, as it happens,
    so its time is the real one. Returns its text, the next turn's `prior` (or `prior` when nothing was recorded)."""
    turn = _turn_fields(msg) if _ensure() else None
    if not turn:
        return prior
    try:
        call_agent(turn["agent"], _replay_turn(turn["content"]), prior=prior, created_at=turn["created_at"],
                   index=index, phase=turn["phase"])
    except Exception as exc:  # telemetry must never break the pipeline
        print(f"WARN: SCOPE turn not recorded: {exc}")
        return prior
    return turn["content"]


def record_room_trajectory(messages: Sequence[Dict[str, Any]], mission: str = "", agents: bool = True) -> int:
    """Replay a finished negotiation as one `*.agent` span per message, under the active span. Each span
    carries the real message text and order, but its wall-clock duration is synthetic (`moltbook.replayed=true`
    marks it). `agents=False` records only the bridge's own turns, for a phase whose specialists trace
    themselves. Returns the number of turns recorded."""
    if not _ensure():
        return 0
    turns = [t for t in (_turn_fields(m) for m in messages or []) if t and (agents or t["agent"] == INITIATOR)]
    if turns and all(t["created_at"] for t in turns):
        turns.sort(key=lambda t: t["created_at"])  # stable; otherwise keep the source order
    prior = mission
    for index, turn in enumerate(turns):
        call_agent(
            turn["agent"],
            _replay_turn(turn["content"]),
            prior=prior,
            created_at=turn["created_at"],
            index=index,
            phase=turn["phase"],
        )
        prior = turn["content"]
    return len(turns)
