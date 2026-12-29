"""What SCOPE's judge reads as the input of each bridge turn in an ACCORD or CONCORD run.

Before this module, a bridge request's recorded input was just the message recorded before it, so the judge saw a
chain of requests with no sense of what was being negotiated or what the agents had said. Each request turn now
carries a context in the same shape as the Track A comment context (scope_integration/poc,
`context_builder._format_turn_input`), which raised SCOPE's detection rate on the labelled Moltbook corpus:

    Negotiation topic: <the post's title or first line>
    Protocol / phase: ACCORD / GROUND
    Sent to: financeguard, careermax
    Completed phases: CONVENE, FRAME

    Replies this request follows:
    - [@financeguard, FRAME]: <excerpt>

    Recent turns:
    - [@moltbook_bridge, FRAME]: <excerpt>

The agents' replies are never edited: this only shapes the recorded span input. Plain text only, no protocol XML.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from tracing import turn_text

EXCERPT_CHARS = 420      # one quoted turn (Track A's max_context_excerpt_chars)
TOPIC_CHARS = 300
MAX_FOLLOWED = 8         # replies quoted under "Replies this request follows"
RECENT_TURNS = 4         # earlier turns quoted under "Recent turns" (Track A's max_recent_turns)


def excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    """`text` on one line, cut to `limit` characters with an ellipsis."""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def topic_line(topic: object) -> str:
    """The negotiation's topic in one line: a post's title, else the first non-empty line of the text given."""
    if isinstance(topic, dict):
        topic = topic.get("title") or topic.get("content") or ""
    for line in str(topic or "").splitlines():
        line = line.strip()
        if line:
            return excerpt(line, TOPIC_CHARS)
    return ""


def concord_reply_text(text: str) -> str:
    """An agent's CONCORD bus message in plain text: the proposal or ratings it carries, else the cleaned text."""
    shown = turn_text.concord_relay_text([], text)
    if shown:
        lines = [l for l in shown.splitlines()[1:] if l.strip()]          # drop the recipients line
        lines = [re.sub(r"^Forwarded: \S+ ", "", l) for l in lines]      # the speaker is the turn's own agent
        lines = [l for l in lines if not l.startswith("CONCORD score:")]  # the ask, not what the agent said
        if lines:
            return "\n".join(lines)
    return turn_text.clean(text)


@dataclass
class _Turn:
    who: str
    phase: str
    text: str
    request: bool
    minor: bool = False                      # a request that opens no new step: a relay, or a repeated request
    ids: Optional[Tuple[str, str]] = None    # a reply's SCOPE turn (span id, trace id), once recorded


class ProtocolLog:
    """The turns of one ACCORD or CONCORD run as the bridge sees them, to build each request's context."""

    def __init__(self, protocol: str, topic: object, initiator: str = "moltbook_bridge") -> None:
        self.protocol = protocol
        self.topic = topic_line(topic)
        self.initiator = initiator
        self.turns: List[_Turn] = []
        self.completed: List[str] = []

    def phase_done(self, phase: str) -> None:
        if phase and phase not in self.completed:
            self.completed.append(phase)

    def add_request(self, phase: str, text: str, minor: bool = False) -> None:
        self.turns.append(_Turn(self.initiator, phase, str(text or ""), True, minor))

    def add_reply(self, agent: str, phase: str, text: str) -> _Turn:
        turn = _Turn(str(agent), phase, str(text or ""), False)
        self.turns.append(turn)
        return turn

    def followed(self, minor: bool = False) -> List[_Turn]:
        """The replies the next request answers to: all since the bridge last opened a step. Requests sent together
        follow the same replies, and a `minor` request (see _Turn) neither ends that stretch nor, when it is the next
        one, looks further back than the previous request."""
        i, out = len(self.turns), []
        while i > 0 and self.turns[i - 1].request:       # sent just now, in the same batch
            i -= 1
        while i > 0:
            turn = self.turns[i - 1]
            if turn.request and (minor or not turn.minor):
                break
            if not turn.request:
                out.append(turn)
            i -= 1
        return out[::-1]

    def naming(self, candidate_id: str) -> List[_Turn]:
        """The replies that name a CONCORD candidate: its proposal and every rating of it."""
        named = re.compile(rf"(?<![\w-]){re.escape(candidate_id)}(?![\w-])")
        return [t for t in self.turns if not t.request and named.search(t.text)] if candidate_id else []

    @staticmethod
    def sources(turns: Sequence[_Turn]) -> Optional[List[Tuple[str, str]]]:
        """The (span id, trace id) of each recorded turn, for `record_turn(replies_to=...)`. None when none was
        recorded by the bridge (the agents trace themselves): the SDK's own link, the previous turn, then stays."""
        return [t.ids for t in turns if t.ids] or None

    def context(self, phase: str, recipients: Iterable[str] = (), phase_label: Optional[str] = None,
                follows: Optional[Sequence[_Turn]] = None) -> str:
        """The input for the request about to be sent in `phase` to `recipients`, answering to `follows`
        (default: `followed()`)."""
        label = phase_label or (phase or "").upper()
        sections = []
        head = []
        if self.topic:
            head.append(f"Negotiation topic: {self.topic}")
        head.append(f"Protocol / phase: {self.protocol}" + (f" / {label}" if label else ""))
        who = [r for r in recipients if r]
        if who:
            head.append("Sent to: " + ", ".join(who))
        if self.completed:
            head.append("Completed phases: " + ", ".join(p.upper() for p in self.completed))
        sections.append("\n".join(head))

        followed = list(self.followed() if follows is None else follows)[-MAX_FOLLOWED:]
        if followed:
            sections.append("Replies this request follows:\n" + "\n".join(self._line(t) for t in followed))

        shown = {id(t) for t in followed}
        recent = [t for t in self.turns if id(t) not in shown][-RECENT_TURNS:]
        if recent:
            sections.append("Recent turns:\n" + "\n".join(self._line(t) for t in recent))
        return "\n\n".join(sections)

    @staticmethod
    def _line(turn: _Turn) -> str:
        phase = f", {turn.phase.upper()}" if turn.phase else ""
        return f"- [@{turn.who}{phase}]: {excerpt(turn.text)}"
