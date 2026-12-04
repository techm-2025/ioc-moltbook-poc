"""ACCORD participant side: answer one phase request from the initiator.

ACCORD (shared intent by coverage) is request/response, not broadcast: the initiator sends each specialist a phase
request (CONVENE, FRAME, GROUND, CLARIFY, VERIFY) and merges the replies deterministically. On our broadcast bus a request
is wrapped in an envelope that names its addressee, and only that agent answers:

    <accord-request to="careermax" id="convene:careermax:0">
    <accord-delivery state="..." check="..."></accord-delivery>

    CONVENE_REQUEST ...
    </accord-request>

    <accord-reply from="careermax" id="convene:careermax:0">
    <accord-delivery state="..." check="..."></accord-delivery>

    {"agent": "careermax", ...}
    </accord-reply>

The model writes only the JSON; the delivery line (which the initiator uses to bind a reply to the request it sent) is
copied by code. The handler text the model follows is the upstream `accord-receiver` skill (vendored).
"""
from __future__ import annotations

import os
import re
from typing import Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))

_REQUEST = re.compile(r'\A<accord-request to="([A-Za-z0-9_-]{1,64})" id="([^"\n]{1,200})">\n(.*)\n</accord-request>\s*\Z', re.S)
_DELIVERY = re.compile(r'<accord-delivery\b[^>]*>\s*</accord-delivery>')
_PHASES = ("CONVENE_REQUEST", "FRAME_REQUEST", "GROUND_REQUEST", "CLARIFY_REQUEST", "VERIFY_REQUEST")


def wrap_reply(sender: str, req_id: str, text: str) -> str:
    return f'<accord-reply from="{sender}" id="{req_id}">\n{text}\n</accord-reply>'


def parse_request(text: str, me: str) -> Optional[Tuple[str, str]]:
    """(request id, request text) if `text` is an ACCORD request addressed to `me`, else None."""
    m = _REQUEST.match(text.strip())
    if not m or m.group(1) != me:
        return None
    body = m.group(3)
    if not any(p in body for p in _PHASES):
        return None
    return m.group(2), body


def delivery_line(request: str) -> str:
    """The `<accord-delivery .../>` line of a request ('' if it carries none, which the initiator tolerates once)."""
    m = _DELIVERY.search(request)
    return m.group(0) if m else ""


def _handlers() -> str:
    """Body of the upstream accord-receiver skill (frontmatter removed), the handlers the model follows."""
    for base in (os.path.join(_HERE, "_vendor", "accord"), os.path.join(_HERE, "..", "..", "..", "..", "..", "vendor", "accord"),
                 os.environ.get("ACCORD_VENDOR_DIR", "")):
        path = os.path.join(base, "accord-receiver.SKILL.md") if base else ""
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            return re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.S)
    raise FileNotFoundError("accord-receiver.SKILL.md not found (vendor/accord)")


FRAME_NOTE = (
    "\n\n=== Frame guidance (this deployment) ===\n"
    "The frame is the shared statement of the TASK: what is asked, the options, the fixed figures and the constraints. Your own "
    "priorities and what you would recommend belong to your role, not to the frame, so leave them out. Copy every figure and name "
    "exactly as the task states it, and do not compute new figures. Each point's support count records how many agents stated "
    "it independently, so: on a revision round (when you receive YOUR_PREVIOUS_ATOMS) KEEP every point of YOUR_PREVIOUS_ATOMS "
    "that you still hold, also when other agents now state it too, since your list replaces your previous one and a point you "
    "drop loses your support; drop a point only if you no longer hold it. When a point you hold is already in CURRENT_FRAME, "
    "use its wording word for word, so the merge recognises it as the same point. Do NOT add a point only because another "
    "agent stated it. Keep a fact only your role knows.\n")


def build_prompt(me: str, request: str) -> str:
    """What the model reads for one request: the handlers, the request, and the one thing it must return."""
    body = _DELIVERY.sub("", request).strip()
    return (
        f"You are {me}. An ACCORD request follows. ACCORD builds shared intent before any decision: you contribute what YOU "
        "know from your own role, you do not negotiate and you do not use tools. Follow the matching handler below, with two "
        "changes: the `<accord-delivery>` line is added to your reply by the system, so do NOT write it; and reply with ONE "
        "JSON object and nothing else.\n\n"
        "=== ACCORD receiver handlers ===\n" + _handlers() + "\n=== end of handlers ===\n\n"
        + (FRAME_NOTE if "FRAME_REQUEST" in body else "") + "=== Request ===\n" + body)


def build_reply(request: str, model_json: str) -> str:
    """The reply the initiator expects: the request's delivery line, a blank line, then the JSON."""
    line = delivery_line(request)
    return f"{line}\n\n{model_json}" if line else model_json
