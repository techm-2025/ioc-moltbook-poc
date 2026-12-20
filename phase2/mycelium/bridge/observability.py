"""
Optional AGNTCY Observe SDK instrumentation for SCOPE.

SCOPE only builds its knowledge graph from spans produced by the Observe SDK
(`session.start/end`, `*.graph`, `*.agent`, `*.tool`, ...), so the decorators here wrap
the SDK's own `@graph`, `@agent`, `@task` and `@tool` and never emit hand-made spans.

Design rules
------------
* Off by default.  Tracing turns on (lazily, on first use) only when the SDK is importable AND either
  `OBSERVE_ENABLED=true` or `OTLP_HTTP_ENDPOINT` is set.  Otherwise every helper in
  this module is a transparent pass-through, so existing runs (Colab, tests) behave
  exactly as before.
* Secrets stay out of traces.  The SDK serializes *every* argument of a decorated
  call into `ioa_observe.entity.input`, including `self`.  Our clients and the bridge
  hold API keys, so `traced()` strips `self` and any `redact=` arguments before the
  SDK sees them and passes them through a closure instead.
* One session per independent run.  Use `observe_session()` (or `session=True` on
  `traced`) at the entry point only; SCOPE analyses a session after `session.end`.

Environment
-----------
OTLP_HTTP_ENDPOINT   OTLP/HTTP collector, e.g. http://localhost:4318
OBSERVE_ENABLED      "true"/"false" to force on/off (default: on iff endpoint is set)
OBSERVE_APP_NAME     service / application id (default: moltbook-mycelium-poc)
OBSERVE_TRACE_CONTENT  SDK switch; set "false" to drop inputs/outputs from spans
                       (SCOPE then has no input/output states to analyse).
"""
from __future__ import annotations

import functools
import inspect
import os
import re
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, Optional, Sequence, Tuple

import importlib.util

import turn_text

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


DEFAULT_APP_NAME = "moltbook-mycelium-poc"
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
    """No auto-instrumented HTTP spans: the SDK would otherwise record every `requests`/urllib3 call (Moltbook reads,
    the summariser's LLM call, and a LiteLLM account check with a user id in its URL) as bare GET/POST spans."""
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
    _install_post_tagger()
    print(f"Observe SDK initialised -> {endpoint}")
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
        _current["post"] = None
        _flush()


_in_session = False
_attempted = False
_current: Dict[str, Optional[str]] = {"id": None, "post": None}
POST_KEY = "moltbook.post.id"


def set_post_id(post_id: Any) -> None:
    """Name the Moltbook post the run in progress negotiates. Every span the bridge starts from now until the
    session ends carries it as `moltbook.post.id` (the span already open, the run's graph span, too), and the
    marker the agents receive carries it as `post=`, so their spans carry it as well. No-op outside a session."""
    if not _ready or not _current["id"] or not post_id:
        return
    _current["post"] = str(post_id)
    annotate(**{POST_KEY: str(post_id)})


def _install_post_tagger() -> None:
    """Add the span processor that stamps `moltbook.post.id` on each new bridge span (see set_post_id)."""
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.trace import SpanProcessor

        class _PostTagger(SpanProcessor):
            def on_start(self, span, parent_context=None):  # noqa: D401
                if _current["post"]:
                    span.set_attribute(POST_KEY, _current["post"])

        trace.get_tracer_provider().add_span_processor(_PostTagger())
    except Exception as exc:  # telemetry only: the spans still go out, without the post id
        print(f"WARN: spans will not carry the Moltbook post id ({exc}).")


def current_session_id() -> Optional[str]:
    """The SCOPE session id of the run in progress, or None (tracing off / outside a run)."""
    return _current["id"]


def scope_marker() -> str:
    """`[scope-session: <id> trace=<trace id> parent=<span id> post=<post id>]` for the run in progress, "" when
    tracing is off. The agents run in other processes, so this is how their own spans (the `scope_observe` Hermes
    plugin) join the bridge's SCOPE session and carry the post id. The bridge saves it in room memory for the task
    (see MyceliumClient.set_scope_marker), and the agents' `mycelium` adapter appends it to every prompt of that task.
    Without an active span it carries the session id only."""
    if not _current["id"]:
        return ""
    trace_id, span_id = _current_span_ids()
    where = f" trace={trace_id} parent={span_id}" if trace_id and span_id else ""
    post = f" post={_current['post']}" if _current["post"] and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", _current["post"]) else ""
    return f"[scope-session: {_current['id']}{where}{post}]"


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


# --- Phase groups -------------------------------------------------------------------------------------------
# The negotiation runs in phases (accord, concord). The bridge opens one `<phase>.task` span per phase, and the
# agents' own turns (other processes, see the `scope_observe` plugin) must become its children so SCOPE shows
# each phase as one group. A wake message does not reliably carry the bridge's text, but its header always
# names the phase (`accord · terms · turn 1 of 9`). So both sides derive the phase span's id from the SCOPE
# session id and the phase name, and the plugin parents a turn under it from the header alone. Keep
# `phase_span_id` identical to the one in hermes/agents/common/plugins/scope_observe.
PHASES = ("accord", "concord")


def phase_span_id(session_id: str, phase: str) -> int:
    import hashlib

    value = int.from_bytes(hashlib.sha256(f"{session_id}:{phase}".encode()).digest()[:8], "big")
    return value or 1


_forced = {"span_id": None}
_patched_generators: set = set()


def _force_next_span_id(span_id: int) -> bool:
    """Make the next span this process starts take `span_id`. False if the SDK's id generator is unreachable."""
    try:
        from ioa_observe.sdk.tracing.tracing import TracerWrapper

        gen = TracerWrapper().get_tracer().id_generator
        if id(gen) not in _patched_generators:
            original = gen.generate_span_id

            def generate_span_id() -> int:
                forced, _forced["span_id"] = _forced["span_id"], None
                return forced or original()

            gen.generate_span_id = generate_span_id  # instance attribute: every tracer shares this generator
            _patched_generators.add(id(gen))
        _forced["span_id"] = span_id
        return True
    except Exception as exc:
        print(f"WARN: SCOPE phase span id not set ({exc}); agent turns stay at the top of the session.")
        return False


def _ensure() -> bool:
    """Initialise on first use (once per process) so no call site needs a startup hook."""
    global _attempted
    if not _ready and not _attempted:
        _attempted = True
        init_observability()
    return _ready


def _end_session(session_id: Optional[str]) -> None:
    """Emit `session.end` as soon as the run is over.

    SCOPE analyses a session only after `session.end`. Left alone, SDK 1.0.56 emits it from a
    watcher thread ~300 s after the session's last span (or at interpreter exit). This does what
    its `exit_handler` does, for one session, and marks it ended so the watcher does not repeat
    it. It relies on SDK internals (hence the pin); if they move, the watcher still ends the session.
    """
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
    A task named after a phase in `PHASES` gets the span id the agents parent their turns under.
    Supports plain positional-or-keyword parameters, which covers this code base.
    """
    if kind not in {"graph", "agent", "task", "tool"}:
        raise ValueError("kind must be one of 'graph', 'agent', 'task', 'tool'")
    phase = name if kind == "task" and name in PHASES else None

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
                if phase and _current["id"]:
                    _force_next_span_id(phase_span_id(_current["id"], phase))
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


REPLAY_SPAN_NS = 1_000_000   # a replayed message is a point in time: its span lasts 1 ms


def _iso_to_ns(created_at: str) -> int:
    """`2026-12-08T17:13:52.934435+00:00` (Mycelium's created_at) as epoch nanoseconds, or 0."""
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000) * 1000


def _pin_active_span_time(created_at: str) -> bool:
    """Move the active span to the message's real time, `created_at`, for REPLAY_SPAN_NS.

    The bridge replays the conductor's messages only once a phase has ended, so without this every
    replayed span is stamped with the moment of the replay and they pile up at the phase's end in
    SCOPE's timeline. The Observe SDK's decorators take no start time, so the SDK span's start is set
    directly and its end pinned. Best effort: returns False and leaves the span as it is otherwise."""
    ns = _iso_to_ns(created_at)
    if ns <= 0:
        return False
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if not hasattr(span, "_start_time") or not span.is_recording():
            return False
        span._start_time = ns  # read when the span is exported
        end = span.end
        span.end = lambda end_time=None: end(end_time=ns + REPLAY_SPAN_NS)  # the decorator ends it on exit
        return True
    except Exception:
        return False


def _replay_turn(content: str) -> Callable[..., str]:
    """Build the replay callable for one message: input = prior message, output = `content`."""

    def turn(prior: str, created_at: str = "", index: int = 0, phase: str = "") -> str:
        timed = _pin_active_span_time(created_at)
        annotate(
            **{
                # SCOPE's Conversation tab shows the input as is: the previous message, not the call's arguments
                "ioa_observe.entity.input": turn_text.request_text(prior) if _content_on() else None,
                "moltbook.replayed": True,  # recorded after the fact; content and order are real
                "moltbook.replay.real_time": timed,  # True: the span sits at the message's created_at
                "moltbook.message.created_at": created_at,
                "moltbook.message.index": index,
                "moltbook.message.phase": phase,
            }
        )
        _plain_output(turn_text.reply_text(content))
        return content

    return turn


OUTPUT_KEY = "ioa_observe.entity.output"


def _content_on() -> bool:
    """The SDK's own content switch: with OBSERVE_TRACE_CONTENT=false no input or output is recorded."""
    return (os.getenv("OBSERVE_TRACE_CONTENT") or "true").strip().lower() == "true"


def _plain_output(text: str) -> None:
    """Record `text` as the active turn span's output as it is. The SDK writes a call's output after it returns,
    JSON-encoded (a string becomes `"...\\n..."`), and SCOPE's Conversation tab shows that field verbatim; so this
    span keeps the plain text and ignores the SDK's later copy. Only the replayed turn spans do this."""
    if not _ready or not _content_on():
        return
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if not span.is_recording():
            return
        write = span.set_attribute
        write(OUTPUT_KEY, text)

        def keep_plain(key: str, value: Any) -> Any:
            if key == OUTPUT_KEY:
                return None
            return write(key, value)

        span.set_attribute = keep_plain  # type: ignore[method-assign]
    except Exception:  # telemetry only: the SDK's JSON copy is the fallback
        pass


def _turn_fields(msg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Normalise the message shapes this repo produces into {agent, content, created_at, phase}.

    * Mycelium room / board messages: sender_handle|sender + content (+ created_at)
    * CONCORD transcript entries:      sender_handle + content + kind
    * ACCORD transcript entries:       {"from", "reply", "phase"} (an agent) or
                                       {"to", "request", "phase"} (the bridge asking that agent)
    """
    if not isinstance(msg, dict):
        return None
    if "reply" in msg:
        agent, content = msg.get("from"), msg.get("reply")
    elif "request" in msg:
        agent, content = "accord_initiator", msg.get("request")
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


def record_room_trajectory(messages: Sequence[Dict[str, Any]], mission: str = "") -> int:
    """Replay a finished negotiation as one `*.agent` span per message.

    The Hermes agents run in their own containers, so the bridge only sees their turns
    after the fact. Each span carries the real message text and order, and, where the message
    has a `created_at`, sits at that real time for 1 ms (`moltbook.replay.real_time=true`);
    without one it keeps the replay's own time. `moltbook.replayed=true` marks every replayed
    span. Returns the number of turns recorded.
    """
    if not _ensure():
        return 0
    turns = [t for t in (_turn_fields(m) for m in messages or []) if t]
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
