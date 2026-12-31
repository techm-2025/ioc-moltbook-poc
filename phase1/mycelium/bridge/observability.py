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
import json
import os
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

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
        from ioa_observe.sdk.instruments import Instruments

        # No automatic HTTP spans: they would record every requests/urllib3 call, among them a LiteLLM account check
        # with a user id in its URL.
        _Observe.init(app_name or os.getenv("OBSERVE_APP_NAME", DEFAULT_APP_NAME), api_endpoint=endpoint,
                      block_instruments={Instruments.REQUESTS, Instruments.URLLIB3})
    except Exception as exc:  # never let telemetry break the pipeline
        print(f"WARN: Observe SDK init failed ({exc}); tracing disabled.")
        return False
    _ready = True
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
        _flush()


_in_session = False
_attempted = False
_current: Dict[str, Optional[str]] = {"id": None}


def current_session_id() -> Optional[str]:
    """The SCOPE session id of the run in progress, or None (tracing off / outside a run)."""
    return _current["id"]


def scope_marker() -> str:
    """`[scope-session: <id>]` for the run in progress, "" when tracing is off.

    Put it in the text the agents receive (the mission). The agents run in other processes, so this is how
    their own spans (see the `scope_observe` Hermes plugin) join the bridge's SCOPE session."""
    return f"[scope-session: {_current['id']}]" if _current["id"] else ""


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


REPLAY_MODEL = "moltbook-replay"   # the LLM SCOPE shows for a replayed turn; no model is called
ENGINE = "CognitiveEngine"
_COPIED_KEYS = ("session.id", "application.id", "agent_id", "gen_ai.conversation.id")
_PLUMBING = ("announce", "coordination_join", "coordination_start")   # carry nothing an agent said
Ids = Tuple[str, str]   # (span id, trace id) of a recorded turn


def _emit_chat(agent_span: Any, prior: str, text: str, speaker: str) -> None:
    """One model-call span under a replayed turn, with the turn's own input and output. SCOPE reads claims only from
    model calls, so without it a turn has no cognitive failures. Same format as phase2/direct (`emit_chat`)."""
    from opentelemetry import trace

    start = time.time_ns() + 100_000   # SCOPE links the call to its agent only if the agent span started first
    chat = trace.get_tracer("ioa.observe.tracer").start_span(
        f"{REPLAY_MODEL}.chat", context=trace.set_span_in_context(agent_span), start_time=start)
    attrs = agent_span.attributes or {}

    def message(role: str, content: str, **extra: Any) -> str:
        return json.dumps([{"role": role, **extra, "parts": [{"type": "text", "content": content}]}], ensure_ascii=False)

    for key, value in {
        **{k: attrs.get(k) for k in _COPIED_KEYS},
        "ioa_start_time": start / 1e9,
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "moltbook",
        "gen_ai.request.model": REPLAY_MODEL,
        "gen_ai.input.messages": message("user", prior) if prior else None,
        "gen_ai.output.messages": message("assistant", text, name=speaker, finish_reason="stop"),
        "ioa_observe.agent.span_id": format(agent_span.get_span_context().span_id, "016x"),
        "moltbook.replayed": True,   # the text is real, the model call is not
    }.items():
        if value is not None:
            chat.set_attribute(key, value)
    chat.end(end_time=start + 800_000)


def _replay_turn(turn: Dict[str, Any], prior: str, sources: Sequence[Ids], index: int) -> Optional[Ids]:
    """Record one message as a turn of its agent and return its ids. `sources` are the turns it answers; they replace
    the SDK's default link, the turn recorded just before, which is wrong when agents answer in parallel."""
    ids: List[Ids] = []

    def run(prior: str) -> str:
        try:
            from opentelemetry import trace

            span = trace.get_current_span()
            ctx = span.get_span_context()
            ids.append((format(ctx.span_id, "016x"), format(ctx.trace_id, "032x")))
            annotate(**{
                "moltbook.replayed": True,  # timing is synthetic; content and order are real
                "moltbook.message.created_at": turn["created_at"],
                "moltbook.message.index": index,
                "moltbook.message.phase": turn["kind"],
            })
            if sources:
                span.set_attribute("ioa_observe.handoff.source.span_ids", tuple(s for s, _ in sources))
                span.set_attribute("ioa_observe.handoff.source.trace_ids", tuple(t for _, t in sources))
            if (os.getenv("OBSERVE_TRACE_CONTENT") or "true").strip().lower() == "true":
                _emit_chat(span, prior, turn["content"], turn["agent"])
        except Exception as exc:  # telemetry must never break the pipeline
            print(f"WARN: SCOPE turn {index} is incomplete: {exc}")
        return turn["content"]

    call_agent(turn["agent"], run, prior=prior)
    return ids[0] if ids else None


def _offer(offer: Any) -> str:
    return "\n".join(f"- {k}: {v}" for k, v in offer.items()) if isinstance(offer, dict) else ""


def _room_turn(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One Mycelium message as {agent, content, created_at, kind, to, round}, its JSON put in plain words.

    `to` is the agent a round message (tick) is for; None means everyone. Returns None for plumbing."""
    if not isinstance(msg, dict):
        return None
    agent, raw, kind = msg.get("sender_handle"), msg.get("content"), str(msg.get("message_type") or "")
    if not agent or not raw or kind in _PLUMBING:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        data = None
    text, to, round_ = str(raw), None, None
    if isinstance(data, dict):
        if kind == "coordination_tick":
            payload = data.get("payload") or data
            to = payload.get("participant_id")
            if data.get("error"):
                text = f"{to}: {data.get('instruction') or data['error']}"
            else:
                round_ = payload.get("round")
                text = f"Round {round_}: do you accept or reject this offer?\n{_offer(payload.get('current_offer'))}"
                if payload.get("next_proposer_id"):
                    text += f"\nOnly {payload['next_proposer_id']} may make a counter-offer."
        elif kind == "coordination_consensus":
            plan = data.get("plan") if isinstance(data.get("plan"), str) else json.dumps(data.get("plan"), ensure_ascii=False)
            text = f"{'The negotiation failed.' if data.get('broken') else 'All agents agreed.'}\n{plan}"
            if data.get("assignments"):
                text += f"\n{_offer(data['assignments'])}"
        elif data.get("offer") and data.get("action") in (None, "counter_offer"):
            text = f"I make a counter-offer:\n{_offer(data['offer'])}"
        elif data.get("action") in ("accept", "reject"):
            text = f"I {data['action']} this offer."
    return {"agent": str(agent), "content": text.strip(), "created_at": str(msg.get("created_at") or ""),
            "kind": kind, "to": to, "round": round_}


def record_room_trajectory(messages: Sequence[Dict[str, Any]], mission: str = "") -> int:
    """Record a finished negotiation as one `*.agent` span per turn, linked the way the messages really went.

    The Hermes agents run in their own containers, so the bridge sees their turns only afterwards. In each round the
    CognitiveEngine sends every agent the same offer (one turn here) and the agents answer in parallel: an answer
    links to its round, the next round or the consensus links to all answers since. Text and order are real, the
    durations are not (`moltbook.replayed=true`). Returns the number of turns recorded."""
    if not _ensure():
        return 0
    ordered = sorted((m for m in messages or [] if isinstance(m, dict)), key=lambda m: str(m.get("created_at") or ""))
    turns: List[Dict[str, Any]] = []
    seen = set()
    for turn in filter(None, map(_room_turn, ordered)):
        # The same round goes to each agent, and the consensus is posted in the session and in the room: one turn each.
        if turn["round"] is not None:
            key: Any = ("round", turn["round"], turn["content"])
        elif turn["kind"] == "coordination_consensus":
            key = ("consensus", turn["content"])
        else:
            key = None
        if key is not None and key in seen:
            continue
        seen.add(key)
        if turn["round"] is not None:
            turn["to"] = None
        turns.append(turn)

    asked: Dict[Optional[str], Tuple[str, Optional[Ids]]] = {None: (mission, None)}   # agent (None: all) -> last request
    # shortcut: an agent's closing text can arrive after the next round is out and is then linked to that round;
    # Mycelium's messages do not say which round a text belongs to.
    answers: List[Tuple[str, Optional[Ids]]] = []                                      # since the last request to all
    for index, turn in enumerate(turns):
        if turn["agent"] == ENGINE:
            read = answers or [asked[None]]
            if turn["to"]:                                                             # a correction to one agent
                read = [a for a in answers if a[0].startswith(f"{turn['to']}: ")][-1:] or [asked[None]]
            ids = _replay_turn(turn, "\n\n".join(t for t, _ in read), [i for _, i in read if i], index)
            if turn["to"]:
                asked[turn["to"]] = (turn["content"], ids)
            else:
                asked, answers = {None: (turn["content"], ids)}, []
        else:
            text, source = asked.get(turn["agent"]) or asked[None]
            ids = _replay_turn(turn, text, [source] if source else [], index)
            answers.append((f"{turn['agent']}: {turn['content']}", ids))
    return len(turns)
