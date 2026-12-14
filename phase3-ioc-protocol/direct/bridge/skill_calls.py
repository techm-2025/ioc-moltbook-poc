"""`run_skill_script`: run an upstream cognition-protocols skill script as a subprocess and record the run
as one `run_skill_script` tool span, so SCOPE lists the skill (ACCORD's or CONCORD's initiator) as enabled
and activated for the post. Every later task (the ACCORD and CONCORD runners, the `ioc_protocol` plugin)
calls this instead of invoking the vendored scripts directly.

Recording goes through `observability.call_tool(name, fn, **inputs)`: it records `inputs` as the tool
span's arguments and `fn`'s return value as its result (via the Observe SDK's `@tool` decorator, which is
`@task` with `tlp_span_kind=TOOL`; see `ioa_observe.sdk.decorators.base.entity_method`), and is a
transparent passthrough to `fn(**inputs)` when tracing is off. We run the script first and hand
`call_tool` a plain function that returns the already-computed result dict, so the span's real start/end
time is the subprocess's own run (the SDK creates the span immediately before calling that function and
ends it immediately after), not `call_tool`'s bookkeeping, and the recorded result is exactly what we
measured (never recomputed or reshaped after the fact).

`entity.input` is corrected in place, not left to the decorator: `call_tool` is always invoked with
keyword-only arguments (`**inputs`), so the SDK's own `_compute_entity_input_json(args, kwargs)` (1.0.56)
always serializes `{"args": [], "kwargs": inputs}` and sets *that* on `ioa_observe.entity.input` -- never
the flat `{"skill", "script", "args", "stdin"}` object SCOPE's metrics decode at the top level. Our
wrapped function runs with that (wrongly-shaped) span already current, before it is ended, so it
overwrites `ioa_observe.entity.input` with the flat JSON, and also sets `gen_ai.tool.call.arguments` (the
SDK never sets that name for this path; SCOPE's ingestion reads either). `entity.output` already comes
out flat (the decorator serializes our own return value as-is), but we set it and its
`gen_ai.tool.call.result` counterpart ourselves too, for the same reason and to keep the pair symmetric
and provable. We also assert `agent_id` (the bridge's SCOPE agent id, `observability.INITIATOR`) and
`session.id`: the SDK's span processor only back-fills those from context, and this call is not nested
inside an `@agent`-decorated span, so `agent_id` would otherwise be left off a tool span SCOPE's
normaliser wants it on. `_current_span()` is the only point that touches OpenTelemetry's API directly, so
a test can patch it (and `is_enabled`) to a fake and assert exactly what gets written, without needing
the SDK installed.

No truncation: the SDK (`ioa_observe-sdk` 1.0.56, the pinned version) only drops an `entity.input` /
`entity.output` attribute outright, never truncates it, and only above a hard-coded 1 MB serialized-JSON
size (`ioa_observe.sdk.decorators.base._is_json_size_valid`); `observability.py` itself adds no
`OBSERVE_*_MAX_CHARS`-style cap on `call_tool`'s tool spans (that env var only caps the unrelated
`*.agent`/`*.tool` spans the `scope_observe` Hermes plugin builds by hand for the agents' own tool calls).
A 50 KB stdout, the largest size this plan tests, is two orders of magnitude under that 1 MB ceiling, so
there is nothing to raise or bypass for it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

from observability import INITIATOR, call_tool, current_session_id, is_enabled


@dataclass
class ScriptRun:
    exit_code: int
    stdout: str
    stderr: str


def _current_span():
    """The OpenTelemetry span the SDK's `@tool` decorator (inside `call_tool`) has already created and
    made current for this call, or `None` when OpenTelemetry is not importable. A no-op (never raises)
    when tracing is on but nothing real is current: OpenTelemetry's own default span silently ignores
    `set_attribute`. A dedicated function so a test can patch this name on the module to hand back a fake
    span and assert exactly what gets written to it, without the real SDK installed.
    """
    try:
        from opentelemetry import trace

        return trace.get_current_span()
    except Exception:
        return None


def _annotate(span: Any, entity_attr: str, gen_ai_attr: str, payload: Dict[str, Any]) -> None:
    """Set `payload`, serialized flat, on both attribute names SCOPE's ingestion reads for a tool span's
    input or output (`ioa_observe.entity.*` and the `gen_ai.tool.call.*` copy). Best effort: a tracing
    failure here must never reach the caller or fail the script run."""
    try:
        text = json.dumps(payload, ensure_ascii=False)
        span.set_attribute(entity_attr, text)
        span.set_attribute(gen_ai_attr, text)
    except Exception:
        pass


def run_skill_script(
    skill: str,
    script_path: str,
    args: Sequence[str],
    stdin: str = "",
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 120.0,
    python: str = sys.executable,
) -> ScriptRun:
    """Run `[python, script_path, *args]`, feeding it `stdin` on stdin, and record one `run_skill_script`
    tool span: recorded arguments `{"skill", "script": basename(script_path), "args", "stdin"}`, recorded
    result `{"exit_code", "stdout", "stderr"}` (`stdout`/`stderr` are the script's own output, byte for
    byte; `exit_code` is its real exit status, never raised as an exception). Both are recorded flat, at
    the top level, on the span SCOPE reads (see the module docstring for why that needs correcting).

    `env` replaces the subprocess's environment entirely (as `subprocess.run` does); omit it to inherit
    this process's environment. `skill` is the skill label SCOPE should show as activated (e.g.
    `l9-accord-initiator`, `l9-concord-initiator`) and is otherwise unused here.
    """
    inputs: Dict[str, Any] = {
        "skill": skill,
        "script": os.path.basename(script_path),
        "args": list(args),
        "stdin": stdin,
    }

    def _run(skill: str, script: str, args: Sequence[str], stdin: str) -> Dict[str, Any]:
        span = _current_span() if is_enabled() else None
        if span is not None:
            _annotate(span, "ioa_observe.entity.input", "gen_ai.tool.call.arguments", inputs)
            try:
                span.set_attribute("agent_id", INITIATOR)
                session_id = current_session_id()
                if session_id:
                    span.set_attribute("session.id", session_id)
            except Exception:  # telemetry must never break the script run
                pass
        completed = subprocess.run(
            [python, script_path, *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=dict(env) if env is not None else None,
            timeout=timeout,
        )
        result = {"exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}
        if span is not None:
            _annotate(span, "ioa_observe.entity.output", "gen_ai.tool.call.result", result)
        return result

    result = call_tool("run_skill_script", _run, **inputs)
    return ScriptRun(exit_code=result["exit_code"], stdout=result["stdout"], stderr=result["stderr"])


def concord02_path(kind: str) -> str:
    """Path to the vendored CONCORD 0.2.0 initiator or receiver script: `concord-0.2/concord-initiator/
    scripts/concord_initiator.py` or `concord-0.2/concord-receiver/scripts/concord_receiver.py`
    (`kind` is `"initiator"` or `"receiver"`), unmodified from upstream commit `22d36f8` (see
    `vendor/README.md`).

    Searches, relative to this file's own directory: `_vendor/concord-0.2/...` first (the layout the
    bridge Docker image and each agent's `ioc_protocol` plugin are seeded with), then
    `../vendor/concord-0.2/...` (running from a source checkout, i.e. this file in `bridge/` with
    `vendor/` as its sibling). Raises `FileNotFoundError` if neither has it.
    """
    if kind not in ("initiator", "receiver"):
        raise ValueError(f"concord02_path: kind must be 'initiator' or 'receiver', got {kind!r}")

    rel = os.path.join("concord-0.2", f"concord-{kind}", "scripts", f"concord_{kind}.py")
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "_vendor", rel),
        os.path.join(here, "..", "vendor", rel),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"concord02_path: no {rel!r} under any of {candidates}")
