"""Run an upstream cognition-protocols skill script as a subprocess and record the run as one
`run_skill_script` tool span, so SCOPE lists the skill (ACCORD's or CONCORD's initiator) as
activated for the post. The ACCORD and CONCORD runners and the `ioc_protocol` plugin call this
instead of invoking the vendored scripts directly.

`observability.call_tool` records keyword args as `{"args": [], "kwargs": inputs}`, not the flat
shape SCOPE's metrics expect, so this module re-annotates the span's `entity.input`/`entity.output`
(and their `gen_ai.tool.call.*` copies) with the flat shape itself, after the script has run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

from tracing.observability import INITIATOR, call_tool, current_session_id, is_enabled


@dataclass
class ScriptRun:
    exit_code: int
    stdout: str
    stderr: str


def _current_span():
    """Current OpenTelemetry span, or None if OpenTelemetry isn't importable.

    A dedicated function so tests can patch it to a fake span without the real SDK installed.
    """
    try:
        from opentelemetry import trace

        return trace.get_current_span()
    except Exception:
        return None


def _annotate(span: Any, entity_attr: str, gen_ai_attr: str, payload: Dict[str, Any]) -> None:
    """Set `payload` on both attribute names SCOPE reads for a tool span's input/output.

    Best effort: a tracing failure here must never fail the script run.
    """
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
    """Run `[python, script_path, *args]`, feeding it `stdin`, and record one `run_skill_script`
    tool span with the script's exit code, stdout and stderr.

    `env` replaces the subprocess's environment entirely; omit it to inherit this process's
    environment. `skill` is just the label SCOPE should show as activated.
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
    """Path to the vendored CONCORD 0.2.0 initiator or receiver script (`kind` is "initiator" or
    "receiver").

    Searches `_vendor/concord-0.2/...` then `../vendor/concord-0.2/...`, relative to bridge/.
    Raises `FileNotFoundError` if neither has it.
    """
    if kind not in ("initiator", "receiver"):
        raise ValueError(f"concord02_path: kind must be 'initiator' or 'receiver', got {kind!r}")

    rel = os.path.join("concord-0.2", f"concord-{kind}", "scripts", f"concord_{kind}.py")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # bridge/
    candidates = [
        os.path.join(here, "_vendor", rel),
        os.path.join(here, "..", "vendor", rel),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"concord02_path: no {rel!r} under any of {candidates}")
