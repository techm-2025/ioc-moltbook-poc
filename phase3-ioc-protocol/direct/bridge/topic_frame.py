"""What the two protocols are asked about, worked out from each post instead of fixed for every post.

ACCORD needs the key terms to agree on, the knowledge the decision needs and the clauses the outcome must satisfy;
CONCORD needs the worst outcome (`x_reject`) and the best one (`x_ideal`) each agent anchors its scale on. These
used to be fixed values written for one scholarship scenario, so every post, scholarship or not, asked the agents
to define "scholarship renewal" and to check "scholarship terms and a safety net": things the post never mentions,
which the agents could only answer by making claims up. For the same reason a key term is never a figure (checked
here) nor the name of an option or place (asked of the model): agents asked to define "State University" invent
what it is.

`frame_topic` asks the LLM once per post for those five values, from the post alone, and checks them: a key term
must occur in the post, and every list and outcome must be present and short. If the call fails or the answer does
not pass, it falls back to the configured values (the old fixed ones), and says why. `TOPIC_FRAMING=fixed` skips
the call and always uses the configured values.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

Ask = Callable[[str, str], str]          # (system prompt, user prompt) -> the model's reply text

MAX_TERMS, MAX_ITEMS = 5, 6

SYSTEM_PROMPT = """
You prepare a decision question for a panel of four advisers, each with one lens:
- financeguard: cost, budget and debt
- careermax: jobs, internships, pay and career outcomes
- studentlife: day-to-day life, wellbeing, community and distance from home
- riskanalyst: what could go wrong: conditions, uncertainty and downside

From the post below, and ONLY from what the post itself says, return ONE JSON object:
{
  "key_terms": ["2 to 5 words or short phrases from the asker's own goals or criteria, word for word as the post has them, that the advisers could read differently (e.g. what counts as a 'paid internship' or 'close to home')"],
  "required_knowledge": ["2 to 6 items of knowledge the decision needs, each one an adviser's lens can hold"],
  "objective_clauses": ["2 to 6 conditions a good answer must meet, taken from the asker's own goals and limits"],
  "x_reject": "one sentence: the outcome where every one of the asker's goals is missed, in the post's own terms",
  "x_ideal": "one sentence: the outcome where every one of the asker's goals is met, in the post's own terms"
}
Rules: a key term is never the name of an option, school, place, person or organisation, and never a figure, amount,
percentage or distance: those are facts, not terms to define. Never introduce anything the post does not mention (no scholarships, loans, aid, conditions or places the
post does not name). Keep the post's figures and names exactly as written. No prose outside the JSON.
""".strip()


@dataclass(frozen=True)
class TopicFrame:
    key_terms: Tuple[str, ...]
    required_knowledge: Tuple[str, ...]
    objective_clauses: Tuple[str, ...]
    x_reject: str
    x_ideal: str
    source: str = "post"                 # "post" (worked out from the post) or "fixed" (the configured values)
    note: str = ""                       # why the fixed values were used, or which terms were dropped
    dropped_terms: Tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def fixed_frame(cfg: Any, note: str = "") -> TopicFrame:
    """The configured values (BridgeConfig's defaults or the ACCORD_* / CONCORD_X_* environment)."""
    return TopicFrame(tuple(cfg.accord_key_terms), tuple(cfg.accord_required_knowledge), tuple(cfg.accord_objective_clauses),
                      cfg.concord_x_reject, cfg.concord_x_ideal, source="fixed", note=note)


def _strings(obj: Dict[str, Any], key: str, lo: int, hi: int, max_len: int) -> List[str]:
    items = obj.get(key)
    if not isinstance(items, list):
        raise ValueError(f"{key} is not a list")
    out = list(dict.fromkeys(s.strip() for s in items if isinstance(s, str) and s.strip()))
    if len(out) < lo:
        raise ValueError(f"{key} has {len(out)} item(s), needs at least {lo}")
    if any(len(s) > max_len for s in out):
        raise ValueError(f"{key} has an item longer than {max_len} characters")
    return out[:hi]


def _sentence(obj: Dict[str, Any], key: str) -> str:
    s = obj.get(key)
    if not isinstance(s, str) or not s.strip():
        raise ValueError(f"{key} is missing")
    if len(s) > 400:
        raise ValueError(f"{key} is longer than 400 characters")
    return s.strip()


_FIGURE = re.compile(r"[\d$%€£]")


def _in_post(term: str, post: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(term.lower()) + r"(?!\w)", post.lower()) is not None


def parse_frame(reply: str, post: str) -> TopicFrame:
    """Check the model's reply against the post. Raises ValueError when it cannot be used."""
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        raise ValueError("no JSON object in the reply")
    obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("the reply is not a JSON object")
    terms = _strings(obj, "key_terms", 1, 10, 60)
    kept = [t for t in terms if _in_post(t, post) and not _FIGURE.search(t)][:MAX_TERMS]
    dropped = tuple(t for t in terms if t not in kept)
    if not kept:
        raise ValueError("none of the key terms occurs in the post")
    x_reject, x_ideal = _sentence(obj, "x_reject"), _sentence(obj, "x_ideal")
    if x_reject.lower() == x_ideal.lower():
        raise ValueError("x_reject and x_ideal are the same")
    return TopicFrame(tuple(kept), tuple(_strings(obj, "required_knowledge", 2, MAX_ITEMS, 200)),
                      tuple(_strings(obj, "objective_clauses", 2, MAX_ITEMS, 240)), x_reject, x_ideal,
                      note=f"dropped terms (not in the post, or a figure): {', '.join(dropped)}" if dropped else "",
                      dropped_terms=dropped)


def frame_topic(title: str, body: str, cfg: Any, ask: Optional[Ask]) -> TopicFrame:
    """The frame for one post: from the post when `cfg.topic_framing` is "per_post" and `ask` gives a usable
    answer, else the configured values with the reason in `note`."""
    if str(getattr(cfg, "topic_framing", "per_post")).lower() != "per_post":
        return fixed_frame(cfg, "TOPIC_FRAMING is not per_post")
    post = f"{title}\n{body}".strip()
    if not body.strip() or ask is None:
        return fixed_frame(cfg, "the post has no text" if not body.strip() else "no LLM to ask")
    try:
        return parse_frame(ask(SYSTEM_PROMPT, f"Post title: {title}\nPost: {body}"), post)
    except Exception as exc:  # the protocols still run, on the configured values
        return fixed_frame(cfg, f"could not use the per-post frame ({type(exc).__name__}: {exc})"[:300])


def litellm_ask(api_key: str, model: str, url: str, timeout: int = 60) -> Ask:
    """An `Ask` that calls the LiteLLM proxy's chat-completions endpoint, asking for a JSON object."""
    import requests

    def ask(system: str, user: str) -> str:
        if not api_key:
            raise ValueError("LITELLM_API_KEY is empty")
        session = requests.Session()
        session.trust_env = False
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_completion_tokens": 2048, "user": "topic-frame", "response_format": {"type": "json_object"}}
        resp = session.post(url, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                            json=body, timeout=timeout)
        if resp.status_code in (400, 422):                  # a model without JSON mode: ask without it
            body.pop("response_format")
            resp = session.post(url, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                                json=body, timeout=timeout)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""
    return ask


def render(frame: TopicFrame) -> str:
    """One line per value, for the console."""
    head = "from the post" if frame.source == "post" else f"FIXED values ({frame.note})"
    lines = [f"Topic frame: {head}", f"  key terms: {', '.join(frame.key_terms)}",
             f"  worst outcome: {frame.x_reject}", f"  best outcome: {frame.x_ideal}"]
    if frame.source == "post" and frame.note:
        lines.append(f"  {frame.note}")
    return "\n".join(lines)


__all__: Sequence[str] = ("TopicFrame", "fixed_frame", "parse_frame", "frame_topic", "litellm_ask", "render")
