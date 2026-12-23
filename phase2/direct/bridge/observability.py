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
import re
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, Optional, Sequence, Tuple, Union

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
    _install_post_tagger()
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
        _current["post"] = _current["goal"] = None
        _reply_to.clear()
        _flush()


_in_session = False
_attempted = False
_current: Dict[str, Optional[str]] = {"id": None, "post": None, "goal": None}
_reply_to: Dict[str, str] = {}   # agent -> span id (16 hex) of the request it is answering, for the marker
_last_turn: Dict[str, Optional[Tuple[str, str]]] = {"ids": None}
HANDOFF_SPANS = "ioa_observe.handoff.source.span_ids"
HANDOFF_TRACES = "ioa_observe.handoff.source.trace_ids"
_AGENT_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SPAN_RE = re.compile(r"[0-9a-f]{16}")


def note_requests(targets: Dict[str, Optional[Tuple[str, str]]]) -> None:
    """Remember, per agent, the span of the request it is about to answer ((span id, trace id) as
    `last_turn_ids` gives it), so the next marker names it (`reply_to=`). Agents not named keep their entry: one
    still answering an earlier request finds that request in a later marker. No-op outside a session."""
    if not _current["id"]:
        return
    for agent, ids in (targets or {}).items():
        if ids and _AGENT_RE.fullmatch(str(agent)) and _SPAN_RE.fullmatch(str(ids[0])):
            _reply_to[str(agent)] = str(ids[0])


def last_turn_ids() -> Optional[Tuple[str, str]]:
    """(span id, trace id) in hex of the turn `record_turn` last recorded, or None (nothing recorded)."""
    return _last_turn["ids"]
POST_KEY = "moltbook.post.id"


def set_post_id(post_id: Any) -> None:
    """Name the Moltbook post the run in progress negotiates. Every span the bridge starts from now until the
    session ends carries it as `moltbook.post.id` (the span already open, the run's graph span, too), and the
    marker the agents receive carries it as `post=`, so their spans carry it as well. No-op outside a session."""
    if not _ready or not _current["id"] or not post_id:
        return
    _current["post"] = str(post_id)
    annotate(**{POST_KEY: str(post_id)})


def goal_text(post: Any) -> str:
    """What a Moltbook post asks, in plain text: its title and its full text. SCOPE takes a session's goal from the
    user message of its first model call, so the before (scope_ingest.py) and after (bridge_service.py) sessions both
    open with this text. The `Title:` label also keeps SCOPE from reading a title such as `7 rules` as JSON."""
    post = post if isinstance(post, dict) else {}
    title, content = str(post.get("title") or "").strip(), str(post.get("content") or "").strip()
    return "\n\n".join(part for part in (f"Title: {title}" if title else "", content) if part)


def open_goal(goal: str) -> None:
    """Make `goal` the plain-text input of the active agent span and of the session's first model call: the bridge's
    next recorded turn carries a chat span with this input (record_turn). No-op outside a session."""
    if not _ready or not _current["id"] or not goal:
        return
    _current["goal"] = goal
    if _content_on():
        annotate(**{"ioa_observe.entity.input": goal})


def close_goal(answer: str, chat_input: str = "") -> None:
    """Make `answer` the plain-text output of the active agent span. With `chat_input`, also record it as a model
    call, for a run whose protocols recorded no final turn: SCOPE's final answer is its last model call's reply."""
    if not _ready or not _current["id"] or not answer:
        return
    if chat_input:
        try:
            from opentelemetry import trace

            emit_chat(trace.get_current_span(), chat_input, answer)
        except Exception:  # telemetry only
            pass
    _plain_output(answer)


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
    """`[scope-session: <id> trace=<trace id> parent=<span id> post=<post id> reply_to=<agent>:<span id>,...]` for the
    run in progress, "" when tracing is off. The bridge posts it on the bus so the agents' own spans (in other
    processes) join the session, nest under the span that posted it, and link to the request each agent is
    answering (`reply_to`, see note_requests). Without an active span it carries the session id only."""
    if not _current["id"]:
        return ""
    trace_id, span_id = _current_span_ids()
    where = f" trace={trace_id} parent={span_id}" if trace_id and span_id else ""
    post = f" post={_current['post']}" if _current["post"] and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", _current["post"]) else ""
    # The request each agent is answering (note_requests): its turn links there. Only with a trace to link in.
    reply_to = (" reply_to=" + ",".join(f"{a}:{s}" for a, s in sorted(_reply_to.items()))
                if _reply_to and where else "")
    return f"[scope-session: {_current['id']}{where}{post}{reply_to}]"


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


def bridge_records_agent_turns() -> bool:
    """SCOPE_AGENT_TURNS=bridge (default): the bridge records every agent reply of ACCORD and CONCORD as one turn (input: the
    request it answers; output: the reply; one model-call span with both), and the agents send SCOPE nothing of
    their own (docker-compose.yml keeps their tracing off). Each agent is then a black box, in the same shape
    as a replayed Moltbook comment (scope_ingest.py). This is the default and the final format (docs/SCOPE.md).
    `agents`, for debugging only: the agents trace their own model calls and tool use. SCOPE_BRIDGE_RECORDS_REPLIES (older switch) still records ACCORD's replies, without the model call."""
    return (os.getenv("SCOPE_AGENT_TURNS") or "bridge").strip().lower() == "bridge"


REPLAY_MODEL = "moltbook-replay"   # the LLM SCOPE shows for a replayed turn's model call; no model is called
_CHAT_OFFSET_NS = 100_000          # 0.1 ms: SCOPE links a *.chat span to its agent only if the agent span started first
_CHAT_COPIED_KEYS = ("session.id", "application.id", "agent_id", "moltbook.post.id", "gen_ai.conversation.id",
                     "moltbook.kind", "moltbook.comment.id", "moltbook.message.phase")


def chat_message(role: str, text: str, name: str = "", **extra: Any) -> Dict[str, Any]:
    """One message as OpenTelemetry's GenAI conventions define it: a role, the speaker's name when known, text parts."""
    return {"role": role, **({"name": name} if name else {}), **extra, "parts": [{"type": "text", "content": text}]}


def emit_chat(agent_span: Any, prior: Union[str, Sequence[Dict[str, Any]]], text: str, start_ns: int = 0,
              length_ns: int = 1_000_000, sender: str = "") -> None:
    """One `moltbook-replay.chat` span under `agent_span`: a model call whose input is `prior` and whose output is
    `text`, both recorded as JSON message lists (`chat_message`, OpenTelemetry's GenAI format). `prior` is a list of
    messages, or one text: then a single user message, from `sender` when that is known. The output is one assistant
    message by the span's own agent. SCOPE turns the span into an LLMCall of the agent call, and its symbolic
    extractor reads claims only from LLM calls: without it a replayed turn yields tasks but no claims. Nothing is sent to a model (`moltbook.replayed`). `start_ns` is the agent span's start (0: now);
    the span fits inside [start_ns, start_ns + length_ns]. Skipped with content tracing off, or with
    SCOPE_INGEST_LLM_SPANS=0. Best effort: a failure here leaves the agent span as it was."""
    if agent_span is None or not text or not _content_on():
        return
    if (os.getenv("SCOPE_INGEST_LLM_SPANS") or "1").strip().lower() in ("0", "false", "no"):
        return
    try:
        from opentelemetry import trace

        attrs = dict(getattr(agent_span, "attributes", None) or {})
        start = (start_ns or time.time_ns()) + _CHAT_OFFSET_NS
        ctx = trace.set_span_in_context(agent_span)
        chat = trace.get_tracer("ioa.observe.tracer").start_span(f"{REPLAY_MODEL}.chat", context=ctx, start_time=start)
        chat.set_attribute("ioa_start_time", start / 1e9)   # SCOPE reads this first; the SDK stamped the clock's time
        for key in _CHAT_COPIED_KEYS:
            if attrs.get(key) not in (None, ""):
                chat.set_attribute(key, attrs[key])
        span_id = format(agent_span.get_span_context().span_id, "016x")
        if isinstance(prior, str):
            prior = [chat_message("user", prior, sender)] if prior else []
        speaker = str(getattr(agent_span, "name", "") or "")
        speaker = speaker[: -len(".agent")] if speaker.endswith(".agent") else speaker
        reply = [chat_message("assistant", text, speaker, finish_reason="stop")]
        for key, value in {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "moltbook",
            "gen_ai.request.model": REPLAY_MODEL,
            "gen_ai.input.messages": json.dumps(list(prior), ensure_ascii=False) if prior else "",
            "gen_ai.output.messages": json.dumps(reply, ensure_ascii=False),
            "ioa_observe.agent.span_id": span_id,
            "moltbook.replayed": True,   # the text is real, the model call is not
        }.items():
            if value not in (None, ""):
                chat.set_attribute(key, value)
        chat.end(end_time=start + max(length_ns - 2 * _CHAT_OFFSET_NS, 1))
    except Exception:  # telemetry only
        pass


RepliesTo = Union[Tuple[str, str], Sequence[Tuple[str, str]], None]   # one (span id, trace id), or several


def _replay_turn(content: str, replies_to: RepliesTo = None, chat: bool = False,
                 chat_input: Optional[str] = None, sender: str = "") -> Callable[..., str]:
    """Build the replay callable for one message: input = `prior` (the previous message, or the turn's context),
    output = `content`. `replies_to` is the turn or turns it answers: SCOPE's reply links, in place of the SDK's
    default (the agent span that ran just before). `chat` adds one model-call span with the same output and, unless
    `chat_input` is given, the same input (`emit_chat`, from `sender`), so SCOPE reads the turn's claims."""

    def turn(prior: str, created_at: str = "", index: int = 0, phase: str = "") -> str:
        annotate(
            **{
                # SCOPE's Conversation tab shows the input as is: the previous message, not the call's arguments
                "ioa_observe.entity.input": prior if _content_on() else None,
                "moltbook.replayed": True,  # timing is synthetic; content and order are real
                "moltbook.message.created_at": created_at,
                "moltbook.message.index": index,
                "moltbook.message.phase": phase,
            }
        )
        _link_and_remember(replies_to)
        if chat:
            try:
                from opentelemetry import trace

                span = trace.get_current_span()
                if span.is_recording():
                    emit_chat(span, prior if chat_input is None else chat_input, content, sender=sender)
            except Exception:
                pass
        _plain_output(content)
        return content

    return turn


def _link_and_remember(replies_to: RepliesTo) -> None:
    """On the active turn span: set its reply links when given, and remember its ids for `last_turn_ids`."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if not span.is_recording():
            return
        pairs = [replies_to] if isinstance(replies_to, tuple) else list(replies_to or ())
        pairs = [p for p in pairs if p and p[0] and p[1]]
        if pairs:
            span.set_attribute(HANDOFF_SPANS, tuple(p[0] for p in pairs))
            span.set_attribute(HANDOFF_TRACES, tuple(p[1] for p in pairs))
        ctx = span.get_span_context()
        _last_turn["ids"] = (format(ctx.span_id, "016x"), format(ctx.trace_id, "032x"))
    except Exception:  # telemetry only
        pass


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


OUTPUT_KEY = "ioa_observe.entity.output"


def _content_on() -> bool:
    """The SDK's own content switch: with OBSERVE_TRACE_CONTENT=false no input or output is recorded."""
    return (os.getenv("OBSERVE_TRACE_CONTENT") or "true").strip().lower() == "true"


def _turn_fields(msg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Normalise the message shapes this repo produces into {agent, content, created_at, phase}.

    * room/board messages: sender_handle|sender + content (+ created_at)
    * CONCORD transcript entries: sender_handle + content + kind (carried through as `phase`)
    * ACCORD transcript entries: {"from", "reply", "phase"} (an agent), {"to", "request", "phase"} (the
      bridge asking that agent), or {"lock", "phase"} (the kernel's result when it locked)

    A message may carry `display`: the text SCOPE's Conversation tab shows (and its judge reads) in place of the
    wire text (turn_text.py). The lock becomes the initiator's last turn: a summary of the locked contract (its
    `display`), or else the kernel's own JSON line (plus `timing`). SCOPE's ACCORD metrics read the contract from
    the kernel's own `run_skill_script` output, which is unchanged either way.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("display"):
        agent = INITIATOR if ("lock" in msg or "request" in msg) else msg.get("from") or msg.get("sender_handle")
        content = msg["display"]
    elif "lock" in msg:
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


def record_turn(msg: Dict[str, Any], prior: str = "", index: int = 0,
                replies_to: RepliesTo = None, chat: bool = False) -> str:
    """Record one message (any shape `_turn_fields` reads) as a `*.agent` span under the active span, as it happens,
    so its time is the real one. `prior` is its input (the previous message, or a context: protocol_context.py);
    `replies_to` the (span id, trace id) of the turn it answers, or a list of them; `chat` adds its model-call span
    (`emit_chat`). The bridge's first turn after `open_goal` always gets one, whose input is the goal.
    Returns its text, the next turn's `prior` (or
    `prior` when nothing was recorded); `last_turn_ids()` then gives the new span's ids."""
    _last_turn["ids"] = None
    turn = _turn_fields(msg) if _ensure() else None
    if not turn:
        return prior
    goal = _current["goal"] if turn["agent"] == INITIATOR else None
    if goal:
        _current["goal"] = None
    # An agent answers the bridge's request. The bridge's own input is the goal or a context built from many turns.
    sender = "" if turn["agent"] == INITIATOR else INITIATOR
    try:
        call_agent(turn["agent"], _replay_turn(turn["content"], replies_to, chat or bool(goal), goal, sender), prior=prior,
                   created_at=turn["created_at"], index=index, phase=turn["phase"])
    except Exception as exc:  # telemetry must never break the pipeline
        print(f"WARN: SCOPE turn not recorded: {exc}")
        return prior
    return turn["content"]


def record_protocol_turn(agent: str, text: str, messages: Sequence[Dict[str, Any]], ask: str = "", protocol: str = "",
                         phase: str = "", reads: Sequence[Tuple[str, str]] = (), start: float = 0.0, end: float = 0.0,
                         details: Any = None, result: Optional[Dict[str, Any]] = None,
                         claims: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """One turn of an ACCORD or CONCORD run in the standard format (protocol_turns.py), under the active span: an
    `<agent>.agent` span from `start` to `end` (epoch seconds) with its model-call span, whose input is `messages` and
    whose output is `text`. `ask` is what the turn was asked, `reads` the turns it links to, `details` its numbers, and
    `result` a step the protocol's code ran ({tool, input, output}), recorded as a tool span. `claims` is the part of
    `text` the model call shows (default: all; "": no model call), as SCOPE reads claims there. The span is written directly,
    not through the SDK's decorator, so that agents answering side by side overlap in SCOPE as they did in the run.
    Returns the turn's (span id, trace id), or None when nothing was recorded."""
    if not _ensure() or not text:
        return None
    try:
        from opentelemetry import trace

        tracer = trace.get_tracer("ioa.observe.tracer")
        begin = int((start or time.time()) * 1e9)
        finish = max(int((end or time.time()) * 1e9), begin + 1_000_000)
        content = _content_on()

        def write(span: Any, values: Dict[str, Any], at_ns: int) -> None:
            for key, value in {"ioa_start_time": at_ns / 1e9, "session.id": _current["id"], "agent_id": agent, **values}.items():
                if value not in (None, "", ()):
                    span.set_attribute(key, value)

        span = tracer.start_span(f"{agent}.agent", start_time=begin)
        ctx = span.get_span_context()
        ids = (format(ctx.span_id, "016x"), format(ctx.trace_id, "032x"))
        write(span, {
            "ioa_observe.span.kind": "agent", "ioa_observe.entity.name": agent, "ioa_observe.agent.span_id": ids[0],
            "ioa_observe.entity.input": ask if content else "", OUTPUT_KEY: text if content else "",
            "protocol.name": protocol, "protocol.phase": phase, "moltbook.message.phase": phase.lower(),
            "protocol.details": json.dumps(details, ensure_ascii=False) if details and content else "",
            "moltbook.replayed": True,   # the text and times are real; the model call recorded under it is not
            HANDOFF_SPANS: tuple(r[0] for r in reads), HANDOFF_TRACES: tuple(r[1] for r in reads)}, begin)
        said = list(messages)
        if result and content:
            done = json.dumps(result.get("output"), ensure_ascii=False)
            tool = tracer.start_span(f"{result['tool']}.tool", context=trace.set_span_in_context(span), start_time=begin + 20_000)
            write(tool, {"ioa_observe.span.kind": "tool", "ioa_observe.entity.name": result["tool"],
                         "ioa_observe.agent.span_id": ids[0],
                         "ioa_observe.entity.input": json.dumps(result.get("input") or {}, ensure_ascii=False),
                         OUTPUT_KEY: done}, begin + 20_000)
            tool.end(end_time=begin + 60_000)
            said.append({"role": "tool", "name": result["tool"], "parts": [{"type": "tool_call_response", "response": done}]})
        shown = text if claims is None else claims
        if shown:
            emit_chat(span, said, shown, start_ns=begin, length_ns=finish - begin)
        span.end(end_time=finish)
        return ids
    except Exception as exc:  # telemetry must never break the pipeline
        print(f"WARN: SCOPE turn not recorded: {exc}")
        return None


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
