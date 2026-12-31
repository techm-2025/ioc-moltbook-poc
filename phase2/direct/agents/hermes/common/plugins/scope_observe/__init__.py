"""SCOPE tracing for a Hermes agent (AGNTCY Observe SDK spans, via Hermes plugin hooks).

The ioc_protocol adapter appends the bridge's `[scope-session: <id>]` marker to every prompt while a session is
open (see ioc_protocol/scope.py); this plugin reads it off the turn and tags the turn's `*.agent`, `*.chat` and
`*.tool` spans with that session id, so SCOPE shows the agent's own LLM and tool use next to the bridge's spans.
A turn with no marker emits nothing. Everything is best effort: a failure is logged at debug level and never
reaches the agent, and spans are written only once the event is over, with its real start and end time.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_MARKER = re.compile(r"\[scope-session:\s*([^\]\s]+)(?:\s+trace=([0-9a-f]{32})(?:\s+parent=([0-9a-f]{16}))?)?"
                     r"(?:\s+post=([A-Za-z0-9_-]{1,100}))?"
                     r"(?:\s+reply_to=([A-Za-z0-9_:,-]{1,6000}))?\s*\]")
# SCOPE's reply link: the span(s) a turn answers. The SDK sets them on its own agent spans; these are built by hand.
HANDOFF_SPANS = "ioa_observe.handoff.source.span_ids"
HANDOFF_TRACES = "ioa_observe.handoff.source.trace_ids"
# The conductor's header in a wake message, e.g. `│ concord · score · turn 3 of 20 · financeguard`.
_PHASE = re.compile(r"^\W*(accord|concord) · ", re.M)
_TRACES: Dict[str, str] = {}            # SCOPE session id -> the bridge's trace id (from the marker)
_POSTS: Dict[str, str] = {}             # SCOPE session id -> the Moltbook post id it negotiates (from the marker)
_MAX_CHARS = int(os.getenv("OBSERVE_AGENT_MAX_CHARS", "8000") or 8000)
_LOCK = threading.RLock()
_STATE: Dict[str, Any] = {"tried": False, "ready": False, "tracer": None, "wrapper": None, "trace": None, "ctx": None}
_SESSIONS: Dict[str, str] = {}          # Hermes session id -> SCOPE session id (from the marker)
_TURNS: Dict[str, Dict[str, Any]] = {}  # turn id -> {"span", "sid", "started"}
_REQUESTS: Dict[str, Dict[str, Any]] = {}  # api request id -> what the request carried
_REVIEW_TURNS: set = set()  # turn ids of Hermes' background review forks (not traced, see _background_review)

AGENT = os.getenv("CONCORD_AGENT_NAME") or os.getenv("MYCELIUM_AGENT_NAME") or "agent"
APP = os.getenv("OBSERVE_APP_NAME") or "moltbook-direct-poc"


def _wanted() -> bool:
    flag = (os.getenv("OBSERVE_ENABLED") or "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    return flag in {"1", "true", "yes", "on"} or bool(os.getenv("OTLP_HTTP_ENDPOINT"))


def _content() -> bool:
    return (os.getenv("OBSERVE_TRACE_CONTENT") or "true").strip().lower() != "false"


def _ready() -> bool:
    """Initialise the SDK on first use. False when tracing is off or the SDK is missing."""
    with _LOCK:
        if _STATE["tried"]:
            return _STATE["ready"]
        _STATE["tried"] = True
        if not _wanted():
            return False
        try:
            from ioa_observe.sdk import Observe
            from ioa_observe.sdk.instruments import Instruments
            from ioa_observe.sdk.tracing.tracing import TracerWrapper
            from opentelemetry import trace, context

            endpoint = os.getenv("OTLP_HTTP_ENDPOINT", "http://localhost:4318")
            # No auto-instrumented HTTP spans (bus polling, the LLM proxy): this plugin builds the spans SCOPE needs.
            Observe.init(APP, api_endpoint=endpoint, block_instruments={Instruments.REQUESTS, Instruments.URLLIB3})
            _STATE.update(tracer=TracerWrapper().get_tracer(), wrapper=TracerWrapper.instance, trace=trace, ctx=context)
            _STATE["ready"] = True
            logger.info("scope_observe: tracing %s agent spans to %s", AGENT, endpoint)
            _install_recorder()
        except Exception as exc:  # no SDK, bad endpoint...
            logger.warning("scope_observe: tracing disabled (%s)", exc)
        return _STATE["ready"]


def _install_recorder() -> None:
    """Also write this agent's spans to OBSERVE_RECORD_DIR/<session>/<agent>.jsonl (span_recorder.py, next to
    this file), so the run can be replayed into SCOPE. Loaded by path: Hermes and the tests load this plugin
    differently, and only some of those ways make it a package."""
    try:
        import importlib.util

        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "span_recorder.py")
        spec = importlib.util.spec_from_file_location("scope_observe_span_recorder", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.install(AGENT)
    except Exception as exc:
        logger.warning("scope_observe: span recorder not installed (%s)", exc)


_PLAIN: Dict[str, Any] = {}


def _plain(kind: str, value: Any) -> Any:
    """`value` as SCOPE's Conversation tab shows it: the protocol prompt or reply in plain text (turn_text.py, next
    to this file, loaded by path like span_recorder.py). The raw prompt and reply stay on the turn's LLM spans. If
    the module cannot be loaded, `value` unchanged."""
    if "mod" not in _PLAIN:
        try:
            import importlib.util

            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "turn_text.py")
            spec = importlib.util.spec_from_file_location("scope_observe_turn_text", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PLAIN["mod"] = mod
        except Exception as exc:
            logger.warning("scope_observe: plain-text turns off (%s)", exc)
            _PLAIN["mod"] = None
    mod = _PLAIN["mod"]
    if mod is None or not isinstance(value, str):
        return value
    try:
        return mod.request_text(value) if kind == "request" else mod.reply_text(value)
    except Exception as exc:  # never lose the turn over its formatting
        logger.debug("scope_observe: %s not made plain (%s)", kind, exc)
        return value


def _text(value: Any) -> str:
    """`value` as text, at most about _MAX_CHARS: keeps the start and the end, dropping the middle, since a
    prompt's request comes after its standing instructions and a message list ends with the latest message --
    a plain head cut would lose what was asked."""
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, default=str, ensure_ascii=False)
        except Exception:
            value = str(value)
    if len(value) <= _MAX_CHARS:
        return value
    head = _MAX_CHARS // 4
    tail = _MAX_CHARS - head
    return f"{value[:head]}\n... [{len(value) - _MAX_CHARS} chars omitted] ...\n{value[-tail:]}"


def _ns(epoch: Optional[float]) -> Optional[int]:
    return int(epoch * 1e9) if isinstance(epoch, (int, float)) and epoch > 0 else None


def _sid(hermes_session: str, *texts: Any) -> Optional[str]:
    """The SCOPE session of this Hermes session: from a marker in `texts`, remembered afterwards."""
    with _LOCK:
        for text in texts:
            m = _MARKER.search(text) if isinstance(text, str) else None
            if m:
                _SESSIONS[hermes_session] = m.group(1)
                if m.group(2):
                    _TRACES[m.group(1)] = m.group(2)
                if m.group(4):
                    _POSTS[m.group(1)] = m.group(4)
                break
        return _SESSIONS.get(hermes_session)


def phase_span_id(session_id: str, phase: str) -> int:
    """Span id of the bridge's `<phase>.task` span. Keep identical to bridge/tracing/observability.phase_span_id."""
    import hashlib

    value = int.from_bytes(hashlib.sha256(f"{session_id}:{phase}".encode()).digest()[:8], "big")
    return value or 1


def _remote(trace_id: str, span_id: int):
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

    return NonRecordingSpan(SpanContext(trace_id=int(trace_id, 16), span_id=span_id,
                                        is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED)))


def _marker_parent(user_message: Any):
    """The span the bridge named in this turn's marker (`trace=.. parent=..`, the direct stack: the ACCORD or
    CONCORD phase span), so SCOPE shows the turn inside that phase. None when the marker names no span."""
    found = _MARKER.findall(user_message) if isinstance(user_message, str) else []
    if found and found[-1][1] and found[-1][2]:
        return _remote(found[-1][1], int(found[-1][2], 16))
    return None


def _reply_source(user_message: Any) -> Optional[tuple]:
    """(span id, trace id) of the bridge request this agent is answering, from the last marker in the turn
    (`reply_to=<agent>:<span id>,...`, in the marker's trace), so SCOPE links the turn to that request. None when
    the marker names no request for this agent."""
    found = _MARKER.findall(user_message) if isinstance(user_message, str) else []
    if not found or not found[-1][1] or not found[-1][4]:
        return None
    for pair in found[-1][4].split(","):
        agent, _, span = pair.partition(":")
        if agent == AGENT and re.fullmatch(r"[0-9a-f]{16}", span):
            return span, found[-1][1]
    return None


def _phase_parent(sid: str, user_message: Any):
    """The bridge's accord / concord span for this turn, named by the wake's header, so SCOPE shows the turn
    inside that phase's group. None (a top-level turn) when the header names no phase or the trace is unknown."""
    marked = _marker_parent(user_message)
    if marked is not None:
        return marked
    m = _PHASE.search(user_message) if isinstance(user_message, str) else None
    trace_id = _TRACES.get(sid)
    if not m or not trace_id:
        return None
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

    return NonRecordingSpan(SpanContext(trace_id=int(trace_id, 16), span_id=phase_span_id(sid, m.group(1)),
                                        is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED)))


def _hex(span) -> str:
    return format(span.get_span_context().span_id, "016x")


def _start(name: str, sid: str, attrs: Dict[str, Any], started: Optional[float], parent=None):
    t = _STATE
    ctx = t["trace"].set_span_in_context(parent) if parent is not None else None
    span = t["tracer"].start_span(name, context=ctx, start_time=_ns(started))
    span.set_attribute("session.id", sid)
    span.set_attribute("application.id", APP)
    # SCOPE's normaliser needs agent_id on every linked span (@agent decorator usually sets it; these are built by hand).
    span.set_attribute("agent_id", AGENT)
    if _POSTS.get(sid):  # the Moltbook post this session negotiates, to find a post's sessions in SCOPE
        span.set_attribute("moltbook.post.id", _POSTS[sid])
    for key, value in attrs.items():
        if value not in (None, ""):
            span.set_attribute(key, value)
    return span


def _end(span, sid: str, ended: Optional[float] = None) -> None:
    span.end(end_time=_ns(ended))
    # The bridge ends the SCOPE session; keep this process's SDK from ending it a second time later.
    wrapper = _STATE["wrapper"]
    try:
        with wrapper._session_lock:
            wrapper._session_last_activity.pop(sid, None)
    except Exception:
        pass


def _turn(turn_id: str, sid: str, user_message: Any, started: Optional[float]) -> Dict[str, Any]:
    with _LOCK:
        turn = _TURNS.get(turn_id)
        if turn is None:
            span = _start(
                f"{AGENT}.agent", sid,
                {"ioa_observe.entity.name": AGENT, "ioa_observe.entity.description": f"Hermes agent {AGENT}",
                 "ioa_observe.entity.input": _text(_plain("request", user_message)) if _content() else ""},
                # 1 ms before the turn's first LLM call (same `started_at`): SCOPE only links a *.chat span to
                # its agent if the agent span started first, so a tie left spans unlinked.
                started - 0.001 if isinstance(started, (int, float)) and started > 0 else started,
                parent=_phase_parent(sid, user_message))
            source = _reply_source(user_message)
            if source:
                span.set_attribute(HANDOFF_SPANS, (source[0],))
                span.set_attribute(HANDOFF_TRACES, (source[1],))
            turn = _TURNS[turn_id] = {"span": span, "sid": sid}
        return turn


def _guard(fn):
    def run(**kw):
        try:
            if _ready():
                fn(**kw)
        except Exception as exc:  # never reach the agent
            logger.debug("scope_observe hook %s failed: %s", fn.__name__, exc, exc_info=True)
    run.__name__ = fn.__name__
    return run


def _background_review() -> bool:
    """True inside Hermes' background review fork (the self-improvement pass that reviews a finished turn). It
    never fires `post_llm_call`, so tracing it would leave agent spans that never end and pass skill
    bookkeeping off as negotiation turns. Bound on the turn's thread by Hermes."""
    try:
        from tools.skill_provenance import is_background_review

        return is_background_review()
    except Exception:
        return False


@_guard
def pre_api_request(**kw) -> None:
    if _background_review():
        with _LOCK:
            _REVIEW_TURNS.add(kw.get("turn_id") or "")
        return
    sid = _sid(kw.get("session_id") or "", kw.get("user_message"), *(
        m.get("content") for m in (kw.get("request_messages") or [])[-6:] if isinstance(m, dict)))
    if not sid:
        return
    _turn(kw.get("turn_id") or "", sid, kw.get("user_message"), kw.get("started_at"))
    with _LOCK:
        _REQUESTS[kw.get("api_request_id") or ""] = {
            "system": kw.get("system_prompt"), "messages": kw.get("request_messages"), "model": kw.get("model"),
            "provider": kw.get("provider"), "turn": kw.get("turn_id") or "", "sid": sid}


def _usage_attrs(usage: Dict[str, Any]) -> Dict[str, int]:
    """Token counts in OpenTelemetry's GenAI names, for SCOPE's LLMCall and its cost.

    Hermes' CanonicalUsage splits the prompt (`input_tokens` uncached, `cache_read/write_tokens` the rest,
    `prompt_tokens` the whole), but OpenTelemetry's `gen_ai.usage.input_tokens` is the whole prompt with the
    cached share reported separately, so cost can price it at the cache rate."""
    def n(*keys: str) -> int:
        for key in keys:
            try:
                if usage.get(key) is not None:
                    return int(usage[key])
            except (TypeError, ValueError):
                continue
        return 0

    cache_read = n("cache_read_tokens", "cache_read_input_tokens")
    cache_write = n("cache_write_tokens", "cache_creation_input_tokens")
    prompt = n("prompt_tokens") or n("input_tokens") + cache_read + cache_write
    output = n("output_tokens", "completion_tokens")
    return {
        "gen_ai.usage.input_tokens": prompt,
        "gen_ai.usage.output_tokens": output,
        "gen_ai.usage.total_tokens": n("total_tokens") or prompt + output,
        "gen_ai.usage.cache_read.input_tokens": cache_read,
        "gen_ai.usage.cache_creation.input_tokens": cache_write,
        "gen_ai.usage.reasoning.output_tokens": n("reasoning_tokens"),   # part of output_tokens
    }


@_guard
def post_api_request(**kw) -> None:
    with _LOCK:
        req = _REQUESTS.pop(kw.get("api_request_id") or "", None)
    if not req:
        return
    turn = _TURNS.get(req["turn"])
    usage = kw.get("usage") or {}
    reply = kw.get("assistant_message")
    attrs: Dict[str, Any] = {
        "gen_ai.provider.name": str(req.get("provider") or "hermes"),
        "gen_ai.request.model": str(kw.get("model") or req.get("model") or ""),
        "gen_ai.response.finish_reasons": str(kw.get("finish_reason") or ""),
        **_usage_attrs(usage),
        "ioa_observe.agent.span_id": _hex(turn["span"]) if turn else "",
    }
    if _content():
        attrs["gen_ai.system_instructions"] = _text(req.get("system"))
        attrs["gen_ai.input.messages"] = _text(req.get("messages"))
        attrs["gen_ai.output.messages"] = _text(getattr(reply, "content", None) or reply)
    span = _start(f"{attrs['gen_ai.request.model'] or 'llm'}.chat", req["sid"], attrs, kw.get("started_at"),
                  parent=turn["span"] if turn else None)
    _end(span, req["sid"], kw.get("ended_at"))


@_guard
def post_tool_call(**kw) -> None:
    sid = _SESSIONS.get(kw.get("session_id") or "")
    if not sid or _background_review() or (kw.get("turn_id") or "") in _REVIEW_TURNS:
        return
    name = str(kw.get("tool_name") or "tool")
    turn = _TURNS.get(kw.get("turn_id") or "")
    ended = time.time()
    started = ended - (kw.get("duration_ms") or 0) / 1000.0
    attrs: Dict[str, Any] = {"ioa_observe.entity.name": name,
                             "ioa_observe.agent.span_id": _hex(turn["span"]) if turn else ""}
    if _content():
        attrs.update({"gen_ai.tool.call.arguments": _text(kw.get("args")), "gen_ai.tool.call.result": _text(kw.get("result")),
                      "ioa_observe.entity.input": _text(kw.get("args")), "ioa_observe.entity.output": _text(kw.get("result"))})
    span = _start(f"{name}.tool", sid, attrs, started, parent=turn["span"] if turn else None)
    if kw.get("status") not in (None, "", "ok"):
        span.set_attribute("error.message", _text(kw.get("error_message") or kw.get("status")))
    _end(span, sid, ended)


@_guard
def post_llm_call(**kw) -> None:
    with _LOCK:
        turn = _TURNS.pop(kw.get("turn_id") or "", None)
    if not turn:
        return
    if _content():
        turn["span"].set_attribute("ioa_observe.entity.output", _text(_plain("reply", kw.get("assistant_response"))))
    _end(turn["span"], turn["sid"])
    try:
        _STATE["wrapper"].flush()
    except Exception:
        pass


def register(ctx) -> None:  # noqa: ANN001 — Hermes PluginContext
    for hook in (pre_api_request, post_api_request, post_tool_call, post_llm_call):
        ctx.register_hook(hook.__name__, hook)
