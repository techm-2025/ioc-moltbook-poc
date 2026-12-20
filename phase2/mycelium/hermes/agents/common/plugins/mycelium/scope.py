"""SCOPE session marker for the mycelium-room adapter (stdlib only).

The bridge saves `[scope-session: <id> trace=<32 hex> parent=<16 hex> post=<Moltbook post id>]` in room memory under
`scope/<slug>` (slug = the task's row id without its board prefix) when it opens each phase of a task. The adapter
reads it on every wake for that task and appends it to the prompt; the scope_observe plugin reads it off the turn to
file the turn's spans under the bridge's SCOPE session and phase. With tracing off the bridge saves nothing and the
prompts are unchanged.
"""
from __future__ import annotations

import os
import re
from typing import Optional

MARKER = re.compile(r"\[scope-session:\s*[^\]\s]+(?:\s+trace=[0-9a-f]{32}(?:\s+parent=[0-9a-f]{16})?)?"
                    r"(?:\s+post=[A-Za-z0-9_-]{1,100})?\s*\]")


def wanted() -> bool:
    """Same switch as the scope_observe plugin: on when OBSERVE_ENABLED is true or OTLP_HTTP_ENDPOINT is set."""
    flag = (os.getenv("OBSERVE_ENABLED") or "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    return flag in {"1", "true", "yes", "on"} or bool(os.getenv("OTLP_HTTP_ENDPOINT"))


def memory_key(task: str) -> str:
    """`scope/<slug>` for a task row id such as `work/k7q2zp-nyu-vs-asu`."""
    return "scope/" + task.strip().rsplit("/", 1)[-1]


def find_marker(text: str) -> Optional[str]:
    """The last SCOPE marker in `text` (whatever wraps it: JSON, markdown), or None."""
    found = MARKER.findall(text) if isinstance(text, str) else []
    return found[-1] if found else None


def tag(prompt: str, marker: Optional[str]) -> str:
    """`prompt` with the SCOPE marker on its last line, or unchanged when there is none."""
    if not marker:
        return prompt
    if prompt.rstrip().endswith(marker):
        return prompt
    return f"{prompt}\n\n{marker}"
