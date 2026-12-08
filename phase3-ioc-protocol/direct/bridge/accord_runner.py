"""ACCORD for the bridge: establish shared intent before the CONCORD run.

ACCORD is orchestrated by one deterministic merge script (upstream `accord_initiator.py`, vendored), driven here as a
subprocess so its own state file, delivery checks and merge rules stay exactly as published. The bridge only moves
messages: it sends each phase request to the addressed agent over the bus, hands the agent's reply back to the script
unedited, and sends whatever the script says is next. When the script reports LOCKED it returns the Intent Contract.

    runner = AccordRunner(bus, agents, state_path)
    result = runner.run(task, key_terms, required_knowledge, objective_clauses)
    result["status"]    # "locked" or "failed"
    result["contract"]  # roster, problem_frame, glossary, verifiable_objective, flagged_items

Request/reply envelopes (see hermes/.../concord_room/accord.py):
    <accord-request to="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-request>
    <accord-reply   from="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-reply>

This file is also the script's launcher: the runner starts every merge step as

    python accord_runner.py <path to accord_initiator.py> <the script's own arguments...>

which loads the vendored script, applies this deployment's two fixes (`install_fixes`) and runs its command line. The
vendored file itself is never modified.

Fix 1, "not applicable" is not a definition. The upstream receiver skill tells an agent to answer "not applicable" for a key
term its role does not use, but the upstream merge (`build_glossary`) clusters that answer with the real definitions, so a
term that only one role uses always comes out `flagged`. Here such answers are left out: the term is judged on the agents
that use it, and the entry lists the others under `not_applicable`. A term that no agent uses gets the status
`not_applicable` (not a defect). Two agents that both define a term differently are still `flagged`, as upstream.

Fix 2, similarity by meaning (only with ACCORD_EMBEDDING=litellm). The script scores "do these two texts say the same thing"
with a local MiniLM model when installed, else with plain text matching, which misses the same fact in other words. This
plugs the proxy's embedding model into the script's own `sim` object (the seam it provides). Settings: ACCORD_EMBEDDING_MODEL
(default azure/text-embedding-3-small), ACCORD_EMBEDDING_URL (default: the LITELLM_URL base + /embeddings), LITELLM_API_KEY,
ACCORD_SIM_MERGE (glossary merge, default 0.70) and ACCORD_SIM_CLARIFY (lower edge of the "near match" band that triggers
CLARIFY, default 0.65). The script's own 0.72 / 0.55 were set for MiniLM: with this model short definitions such as "not
applicable ..." score 0.6-0.7 whatever the term, so the 0.55 edge flagged every term. The task-point merge threshold
(GROUP_THRESHOLD, 0.72) is left as published. If the endpoint fails, the script uses text matching from then on and one
line starting with EMBED_LOG_PREFIX goes to stderr; the runner forwards it to the bridge log.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from observability import traced

logger = logging.getLogger("accord_runner")

_REPLY = re.compile(r'\A<accord-reply from="([A-Za-z0-9_-]{1,64})" id="([^"\n]{1,200})">\n(.*)\n</accord-reply>\s*\Z', re.S)
EMBED_LOG_PREFIX = "accord_embed:"
DEFAULT_EMBEDDING_MODEL = "azure/text-embedding-3-small"


class AccordCliError(Exception):
    """The merge script refused a command (`ok: false`); `hint` is its `next` line."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


# =========================================================================== the vendored merge script and its fixes

def find_script(explicit: str = "") -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (explicit, os.environ.get("ACCORD_SCRIPT", ""), os.path.join(here, "_vendor", "accord", "accord_initiator.py"),
              os.path.join(here, "..", "vendor", "accord", "accord_initiator.py")):
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    raise FileNotFoundError("accord_initiator.py not found (vendor/accord)")


def load_script(script_path: str, name: str = "accord_initiator_patched"):
    """Import the vendored script from its path as module `name` (without running its command line)."""
    spec = importlib.util.spec_from_file_location(name, script_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def embedding_enabled() -> bool:
    return os.environ.get("ACCORD_EMBEDDING", "off").lower() == "litellm"


def install_fixes(module, embedder=None) -> None:
    """Apply both fixes to the loaded script; the embedding one only when ACCORD_EMBEDDING=litellm. Safe to call twice."""
    patch_not_applicable(module)
    if embedding_enabled():
        patch_similarity(module, embedder)


# --------------------------------------------------------------------------- fix 1: "not applicable" glossary answers

# "not applicable", "n/a", "N/A — outside my lens", "none", "not used by my role", "outside my scope" ...
_NOT_APPLICABLE = re.compile(
    r"^\W*(?:not\s+applicable|n\s*/\s*a|none|not\s+used|not\s+relevant|irrelevant|outside\s+(?:my|the|our)\s+(?:lens|scope|role|domain))\b",
    re.I)


def is_not_applicable(definition: str) -> bool:
    return bool(_NOT_APPLICABLE.match(definition or ""))


def patch_not_applicable(module) -> None:
    """Wrap `module.build_glossary` so that "not applicable" answers are not counted as definitions."""
    if getattr(module, "_not_applicable_patch", False):
        return
    upstream = module.build_glossary

    def build_glossary(terms):
        used = [t for t in terms if not is_not_applicable(t[1])]
        unused: Dict[str, List[str]] = {}
        for term, unit, agent in terms:
            if is_not_applicable(unit):
                unused.setdefault(term, []).append(agent)
        entries, ambiguous = upstream(used)
        for e in entries:
            if e["term"] in unused:
                e["not_applicable"] = list(dict.fromkeys(unused[e["term"]]))
        defined = {e["term"] for e in entries}
        for term, agents in unused.items():
            if term not in defined:
                entries.append({"term": term, "status": "not_applicable", "not_applicable": list(dict.fromkeys(agents))})
        return entries, ambiguous

    module.build_glossary = build_glossary
    module._not_applicable_patch = True


# --------------------------------------------------------------------------- fix 2: similarity from the proxy's embeddings


def embeddings_url() -> str:
    explicit = os.environ.get("ACCORD_EMBEDDING_URL", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("LITELLM_URL", "https://litellm.prod.outshift.ai/v1/chat/completions").strip().rstrip("/")
    for tail in ("/chat/completions", "/embeddings"):
        if base.endswith(tail):
            base = base[: -len(tail)]
    if not base.endswith("/v1"):                      # OpenAI-compatible path; LITELLM_URL may be a bare host or a /v1 base
        base += "/v1"
    return base + "/embeddings"


class LiteLLMEmbedder:
    """Has the one method the script calls on its embedder: encode(list of text) -> list of vectors."""

    def __init__(self, url: str = "", model: str = "", api_key: str = "", timeout: float = 30.0) -> None:
        self.url = url or embeddings_url()
        self.model = model or os.environ.get("ACCORD_EMBEDDING_MODEL", "").strip() or DEFAULT_EMBEDDING_MODEL
        self.api_key = api_key or os.environ.get("LITELLM_API_KEY", "")
        self.timeout = timeout

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        req = urllib.request.Request(
            self.url, data=json.dumps({"model": self.model, "input": list(texts)}).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.load(resp)["data"]
        return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]


def patch_similarity(module, embedder=None) -> None:
    """Point the module's `sim` at `embedder` (default: LiteLLMEmbedder); a failed call falls back to text matching."""
    if getattr(module, "_embedding_patch", False):
        return
    module.SIM_MERGE = float(os.environ.get("ACCORD_SIM_MERGE", "0.70"))
    module.SIM_CLARIFY = float(os.environ.get("ACCORD_SIM_CLARIFY", "0.65"))
    sim = module.sim
    sim._embedder, sim._tried = embedder or LiteLLMEmbedder(), True
    original = sim._vectors
    failed = []

    def vectors(texts):
        if failed:                                          # the endpoint already failed in this process: do not call it again,
            return None                                     # a merge makes many comparisons and each failed call costs a round trip
        try:
            return original(texts)
        except Exception as exc:  # network, quota, bad answer: keep ACCORD running on text matching
            failed.append(1)                                # one stderr line per process, not one per comparison
            print(f"{EMBED_LOG_PREFIX} embeddings unavailable ({type(exc).__name__}: {str(exc)[:120]}), using text matching",
                  file=sys.stderr)
            return None

    sim._vectors = vectors
    module._embedding_patch = True


# =========================================================================== bus messages


def wrap_request(to: str, req_id: str, text: str) -> str:
    return f'<accord-request to="{to}" id="{req_id}">\n{text}\n</accord-request>'


def parse_reply(text: str) -> Optional[Tuple[str, str, str]]:
    """(agent, request id, reply body) of an <accord-reply> bus message, else None."""
    m = _REPLY.match(text.strip())
    return (m.group(1), m.group(2), m.group(3)) if m else None


def render_contract(contract: Dict[str, Any], max_atoms: int = 12) -> str:
    """The locked Intent Contract as plain text for the CONCORD `context`."""
    lines: List[str] = []
    atoms = contract.get("problem_frame") or []
    if atoms:
        lines.append("Shared problem frame (agreed by the agents, with how many stated each):")
        for a in atoms[:max_atoms]:
            note = "" if a.get("support", 1) > 1 else " [stated by one agent only]"
            lines.append(f"- {a.get('text')}{note}")
    gloss = [g for g in (contract.get("glossary") or []) if g.get("term") and g.get("status") != "not_applicable"]
    if gloss:
        lines.append("Glossary:")
        for g in gloss:
            used_by = g.get("agents") or []
            note = f" (used by {', '.join(used_by)} only)" if g.get("not_applicable") and used_by else ""
            lines.append(f"- {g.get('term')}: {g.get('definition') or g.get('unit') or g.get('status')}{note}")
    checks = (contract.get("verifiable_objective") or {}).get("checks") or []
    if checks:
        lines.append("Acceptance checks (who verifies what):")
        for c in checks:
            lines.append(f"- {c.get('criterion')} (assigned to {c.get('assigned_to')})")
    gaps = (contract.get("verifiable_objective") or {}).get("uncovered") or []
    if gaps:
        lines.append("Knowledge gaps (held by no agent): " + "; ".join(str(g) for g in gaps))
    flagged = contract.get("flagged_items") or []
    if flagged:
        lines.append("Flagged, not resolved: " + "; ".join(str(f) for f in flagged))
    return "\n".join(lines)


# =========================================================================== the run


class AccordRunner:
    def __init__(self, bus, agents: Sequence[str], state_path: str, script_path: str = "", me: str = "bridge",
                 reply_timeout: float = 300.0, resends: int = 1, max_refusals: int = 2, poll_seconds: float = 1.0,
                 overall_timeout: float = 1500.0, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, python: str = sys.executable) -> None:
        self.bus, self.agents, self.me = bus, tuple(agents), me
        self.state_path, self.script = state_path, find_script(script_path)
        self.reply_timeout, self.resends, self.max_refusals = reply_timeout, resends, max_refusals
        self.poll, self.overall_timeout = poll_seconds, overall_timeout
        self.clock, self.sleep, self.python = clock, sleep, python

    # ------------------------------------------------------------------ the merge script

    def _cli(self, *args: str) -> Dict[str, Any]:
        env = dict(os.environ, ACCORD_EMBEDDING=os.environ.get("ACCORD_EMBEDDING", "off"))
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        cmd = [self.python, os.path.abspath(__file__), self.script, "--state", self.state_path, *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
        for line in (proc.stderr or "").splitlines():
            if line.startswith(EMBED_LOG_PREFIX):                  # the embedding endpoint failed and text matching was used
                print(f"[ACCORD] {line}", flush=True)
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise AccordCliError(f"unreadable output (exit {proc.returncode}): {(proc.stdout or proc.stderr)[:300]}")
        if not out.get("ok"):
            raise AccordCliError(str(out.get("error", "error")), str(out.get("next", "")))
        return out["data"]

    def _move_past_clarify(self) -> Tuple[str, Dict[str, str]]:
        """Leave a CLARIFY that did not resolve every ambiguous term, and issue the VERIFY requests.

        The upstream self-driving `handle` infers the phase from its state, and while `clarify_terms` is non-empty it
        keeps answering "clarify" with nobody left to ask: it never reaches VERIFY. That happens when a term is still
        ambiguous after the clarification round. The term stays `flagged` in the glossary (and so in the contract); we
        record the fact as a defect, clear the pending list the way a resolved CLARIFY would, and ask the script for
        the next action. The vendored script itself is not modified.
        """
        from pathlib import Path
        mod = load_script(self.script, "accord_initiator_vendored")
        install_fixes(mod)                                       # the same fixes and similarity as the subprocess calls
        with mod.locked_state(Path(self.state_path)) as st:
            left = sorted({str(c.get("term")) for c in st.get("clarify_terms") or []})
            st["clarify_terms"] = []
            st["defects"].append(f"clarify_unresolved: {', '.join(left)}")
            action = mod.current_action(st)
            mod._mark_issued(st, action["phase"], list(action["messages"]), action["messages"])
        logger.warning("ACCORD: CLARIFY left %s ambiguous; moving on to %s with the term(s) flagged", left, action["phase"])
        return action["phase"], action["messages"]

    # ------------------------------------------------------------------ the run

    @traced("task", "accord_intent_alignment")
    def run(self, task: str, key_terms: Sequence[str], required_knowledge: Sequence[str],
            objective_clauses: Sequence[str]) -> Dict[str, Any]:
        rk, oc = json.dumps(list(required_knowledge)), json.dumps(list(objective_clauses))
        if os.path.exists(self.state_path):
            os.remove(self.state_path)                    # one session per file; `init` resets it anyway
        cursor = self.bus.last()
        transcript: List[Dict[str, str]] = []
        pending: Dict[Tuple[str, str], Dict[str, Any]] = {}   # (phase, agent) -> {text, sent, attempt, refusals}

        def issue(phase: str, agent: str, text: str, attempt: int = 0, refusals: int = 0) -> None:
            rid = f"{phase}:{agent}:{attempt}"
            self.bus.post(self.me, wrap_request(agent, rid, text))
            pending[(phase, agent)] = {"text": text, "sent": self.clock(), "attempt": attempt, "refusals": refusals}
            transcript.append({"to": agent, "phase": phase, "request": text})

        def issue_all(phase: str, messages: Dict[str, str]) -> None:
            for agent, text in messages.items():
                issue(phase, agent, text)

        def fail(why: str, **extra: Any) -> Dict[str, Any]:
            logger.error("ACCORD failed: %s", why)
            return {"status": "failed", "error": why, "contract": None, "transcript": transcript, **extra}

        try:
            first = self._cli("init", "--specialists", ",".join(self.agents), "--key-terms", ",".join(key_terms), "--task", task)
        except AccordCliError as exc:
            return fail(f"init refused: {exc}")
        issue_all(first.get("phase", "convene"), first.get("messages", {}))

        started = self.clock()
        while self.clock() - started < self.overall_timeout:
            msgs, cursor = self.bus.fetch(cursor)
            for m in msgs:
                parsed = parse_reply(m["text"]) if m.get("from") != self.me else None
                if not parsed:
                    continue
                agent, rid, body = parsed
                phase = rid.rsplit(":", 2)[0] if rid.count(":") >= 2 else ""
                slot = pending.get((phase, agent))
                if slot is None or not rid.startswith(f"{phase}:{agent}:"):
                    continue                              # stale, duplicate or unexpected reply
                transcript.append({"from": agent, "phase": phase, "reply": body})
                try:
                    out = self._cli("handle", "--agent", agent, "--reply", body, "--required-knowledge", rk,
                                    "--objective-clauses", oc)
                except AccordCliError as exc:
                    if slot["refusals"] >= self.max_refusals:
                        return fail(f"{agent} could not give a valid {phase} reply: {exc}")
                    note = f"\n\nREFUSED: {exc}. Nothing was recorded.\nNEXT: {exc.hint or 'answer again in the shape the handler specifies.'}"
                    issue(phase, agent, slot["text"].split("\n\nREFUSED:")[0] + note, slot["attempt"] + 1, slot["refusals"] + 1)
                    continue
                del pending[(phase, agent)]
                if out.get("status") == "LOCKED":
                    return {"status": "locked", "contract": out.get("locked_intent_contract"), "transcript": transcript,
                            "error": None}
                issue_all(out.get("phase", phase), out.get("messages") or {})
                if (out.get("status") == "NONE" and out.get("phase") == "clarify" and not out.get("awaiting")
                        and not out.get("still_waiting_this_phase")):
                    next_phase, next_messages = self._move_past_clarify()
                    issue_all(next_phase, next_messages)
            now = self.clock()
            for (phase, agent), slot in list(pending.items()):
                if now - slot["sent"] < self.reply_timeout:
                    continue
                if slot["attempt"] >= self.resends:
                    return fail(f"{agent} did not answer the {phase} request within {self.reply_timeout:.0f}s "
                                f"({slot['attempt'] + 1} attempts)")
                issue(phase, agent, slot["text"], slot["attempt"] + 1, slot["refusals"])
            self.sleep(self.poll)
        return fail(f"ACCORD did not finish within {self.overall_timeout:.0f}s")

# =========================================================================== command line (the subprocess)


def main(argv: Sequence[str]) -> int:
    """Run the vendored script's own command line with the fixes installed: argv = [script path, its arguments...]."""
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    module = load_script(argv[0])
    install_fixes(module)
    return module.main(list(argv[1:]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
