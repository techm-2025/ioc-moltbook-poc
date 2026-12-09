"""SCOPE session marker handling for the concord_room adapter (stdlib only).

The bridge opens one SCOPE session per negotiation. While it is open the bridge posts on the bus

    [scope-session: <id> trace=<32 hex> parent=<16 hex>]   when the run starts, and again when each phase
                                                           (ACCORD, CONCORD) starts, naming that phase's span
    [scope-session-end: <id>]                              when it is over

The adapter takes these lines off the stream before the protocol node sees them (they are not protocol
messages), and appends the open marker to every prompt it gives the Hermes model. The scope_observe plugin
reads it from the turn and files the turn's spans under the bridge's SCOPE session. With tracing off at the
bridge nothing is posted and prompts are unchanged.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

_OPEN = re.compile(r"^\s*(\[scope-session:\s*[^\]\s]+(?:\s+trace=[0-9a-f]{32}(?:\s+parent=[0-9a-f]{16})?)?\s*\])\s*$")
_END = re.compile(r"^\s*\[scope-session-end:\s*([^\]\s]+)\s*\]\s*$")


def open_marker(session_id: str) -> str:
    return f"[scope-session: {session_id}]"


def end_marker(session_id: str) -> str:
    return f"[scope-session-end: {session_id}]"


def update(text: str, current: Optional[str]) -> Tuple[bool, Optional[str]]:
    """(is_marker, marker now in force) for one bus message. A non-marker message leaves `current` as is."""
    if not isinstance(text, str):
        return False, current
    m = _OPEN.match(text)
    if m:
        return True, m.group(1)
    m = _END.match(text)
    if m:
        # close only the session that is open; a late end of an older session changes nothing
        closes = current is not None and re.search(rf"\[scope-session:\s*{re.escape(m.group(1))}[\s\]]", current)
        return True, None if closes else current
    return False, current


def tag(prompt: str, marker: Optional[str]) -> str:
    """`prompt` with the SCOPE marker on its last line, or unchanged when no session is open."""
    return f"{prompt}\n\n{marker}" if marker else prompt
