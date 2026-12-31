"""SCOPE session marker handling for the ioc_protocol adapter (stdlib only).

The bridge posts `[scope-session: <id> trace=<32 hex> parent=<16 hex> post=<Moltbook post id>
reply_to=<agent>:<16 hex>,...]` on the bus when a session or phase (ACCORD, CONCORD) starts and before each batch of
requests (`reply_to` names the span of the request each agent is answering), and `[scope-session-end: <id>]` when
it ends. The adapter strips these lines before
the protocol node sees them and appends the open marker to every model prompt; scope_observe reads it off the
turn to file the turn's spans under the bridge's SCOPE session. With tracing off nothing is posted and prompts
are unchanged.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

_OPEN = re.compile(r"^\s*(\[scope-session:\s*[^\]\s]+(?:\s+trace=[0-9a-f]{32}(?:\s+parent=[0-9a-f]{16})?)?"
                   r"(?:\s+post=[A-Za-z0-9_-]{1,100})?"
                   r"(?:\s+reply_to=[A-Za-z0-9_-]{1,64}:[0-9a-f]{16}(?:,[A-Za-z0-9_-]{1,64}:[0-9a-f]{16}){0,63})?\s*\])\s*$")
_END = re.compile(r"^\s*\[scope-session-end:\s*([^\]\s]+)\s*\]\s*$")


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
