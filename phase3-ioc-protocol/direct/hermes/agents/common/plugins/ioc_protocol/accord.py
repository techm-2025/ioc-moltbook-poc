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

    req = parse_request(text, "careermax")      # (id, request) when `text` is an ACCORD request for careermax
    if req:
        await answer("careermax", *req, ask=ask_hermes, broadcast=post_to_bus)

`ask(prompt, chat)` returns the model's reply text; `broadcast(text)` posts one message on the bus. The adapter routes
every bus message here or to concord.py. No Hermes imports, so this can be tested on its own.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Awaitable, Callable, Optional, Tuple

try:
    from .replies import extract_json  # when loaded as a package (Hermes)
except ImportError:  # pragma: no cover - flat import in tests
    from replies import extract_json  # type: ignore

_HERE = os.path.dirname(os.path.abspath(__file__))
logger = logging.getLogger("ioc_protocol.accord")

Ask = Callable[[str, str], Awaitable[str]]
Broadcast = Callable[[str], Awaitable[None]]
MAX_ANSWER_ATTEMPTS = 3   # the first try plus at most 2 retries when the reply holds no JSON object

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


def _handlers(phase: Optional[str] = None) -> str:
    """Body of the upstream accord-receiver skill (frontmatter removed), the handlers the model follows.

    With `phase`, only that phase's `## Handler:` section is kept, beside the shared sections (the override, the
    prefix map, the delivery line, the rules). The model needs no other handler to answer, and the EXECUTION_REQUEST
    one, which this deployment never sends, documents the `LOCKED_INTENT_CONTRACT:` marker: pasted into every prompt
    it reads to SCOPE's AccordRelayedValid as a relayed contract that does not parse, scored 0 although none was sent."""
    return _keep_handler(_skill_body(), phase) if phase else _skill_body()


def _keep_handler(body: str, phase: str) -> str:
    """`body` without the `## Handler: X` sections for any X other than `phase` (each section runs to the next `## `)."""
    parts = re.split(r"(?m)^(?=## )", body)
    return "".join(p for p in parts if not p.startswith("## Handler:") or p.startswith(f"## Handler: {phase}"))


def _skill_body() -> str:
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

GROUND_NOTE = (
    "\n\n=== Ground guidance (this deployment) ===\n"
    "Answer with a definition, never 'not applicable' (nor 'n/a', 'none', 'not used', 'not relevant', 'outside my lens/scope/"
    "role/domain', or anything to that effect), even for a term your role does not usually track. The merge that reads your "
    "answer treats every unit you give as a real definition like any other: an honest 'not applicable' is read the same as a "
    "disagreement with the other agents over what the term means, not as your role having no opinion, so it makes the term "
    "come out flagged instead of agreed. Give your own best, honest account of what the term means and how you would measure "
    "or express it from your role's perspective -- general knowledge is fine where your role has no specialised one -- instead "
    "of saying it does not apply to you.\n")


def build_prompt(me: str, request: str) -> str:
    """What the model reads for one request: the handlers, the request, and the one thing it must return."""
    body = _DELIVERY.sub("", request).strip()
    found = [(body.find(p), p) for p in _PHASES if p in body]
    phase = min(found)[1] if found else None      # the request's own prefix: the first phase name in it
    return (
        f"You are {me}. An ACCORD request follows. ACCORD builds shared intent before any decision: you contribute what YOU "
        "know from your own role, you do not negotiate and you do not use tools. Follow the matching handler below, with two "
        "changes: the `<accord-delivery>` line is added to your reply by the system, so do NOT write it; and reply with ONE "
        "JSON object and nothing else.\n\n"
        "=== ACCORD receiver handlers ===\n" + _handlers(phase) + "\n=== end of handlers ===\n\n"
        + (FRAME_NOTE if "FRAME_REQUEST" in body else "") + (GROUND_NOTE if "GROUND_REQUEST" in body else "")
        + "=== Request ===\n" + body)


def build_reply(request: str, model_json: str) -> str:
    """The reply the initiator expects: the request's delivery line, a blank line, then the JSON."""
    line = delivery_line(request)
    return f"{line}\n\n{model_json}" if line else model_json


async def answer(me: str, req_id: str, request: str, ask: Ask, broadcast: Broadcast,
                 attempts: int = MAX_ANSWER_ATTEMPTS) -> bool:
    """Answer one ACCORD phase request: the model writes the JSON, code adds the delivery line and the envelope.
    A reply with no JSON object is refused and the request asked again, at most `attempts` times in all; after that
    the initiator's timeout decides. True if a reply was sent."""
    state = re.search(r'state="([^"]+)"', request)
    chat = "accord-" + (state.group(1) if state else req_id)
    prompt = build_prompt(me, request)
    for attempt in range(1, attempts + 1):
        data = extract_json(await ask(prompt, chat))
        if data is not None:
            await broadcast(wrap_reply(me, req_id, build_reply(request, json.dumps(data, ensure_ascii=False))))
            return True
        logger.warning("%s: ACCORD %s: no JSON object in the reply (attempt %d/%d)", me, req_id, attempt, attempts)
        prompt = ("refused: your reply had no JSON object. Nothing was sent.\nNEXT: reply with ONE JSON object in the "
                  "shape the handler for this request specifies, and nothing else.\n\n" + build_prompt(me, request))
    logger.error("%s: ACCORD %s: gave up; the initiator's timeout will decide", me, req_id)
    return False
