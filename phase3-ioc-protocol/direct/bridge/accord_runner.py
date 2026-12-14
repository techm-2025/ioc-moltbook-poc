"""ACCORD for the bridge: establish shared intent before the CONCORD run.

ACCORD is orchestrated by one deterministic merge script (upstream `accord_initiator.py`, vendored), driven here as a
subprocess so its own state file, delivery checks and merge rules stay exactly as published. The bridge only moves
messages: it sends each phase request to the addressed agent over the bus, hands the agent's reply back to the script
unedited, and sends whatever the script says is next. When the script reports LOCKED it returns the Intent Contract.

    runner = AccordRunner(bus, agents, state_path)
    result = runner.run(task, key_terms, required_knowledge, objective_clauses)
    result["status"]    # "locked" or "failed"
    result["contract"]  # roster, problem_frame, glossary, verifiable_objective, flagged_items

With `runner.initiator` set (an `initiator_inputs.Initiator`), the arguments `key_terms`, `required_knowledge` and
`objective_clauses` are only the fallback: the GROUND key terms are nominated from the agents' merged frame once FRAME
closes, and the VERIFY required knowledge and objective clauses are derived from that frame, as the protocol has the
initiator do. They are written into the script's state just before the request that carries them is built.

Request/reply envelopes (see hermes/.../ioc_protocol/accord.py):
    <accord-request to="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-request>
    <accord-reply   from="<agent>" id="<phase>:<agent>:<attempt>"> ... </accord-reply>

Every merge step (`init`, then one phase subcommand per completed phase: `roster`, `frame`, `glossary`, `verify`;
see `_record_reply`) runs the vendored `accord_initiator.py` exactly as published, through
`skill_calls.run_skill_script(skill="l9-accord-initiator", ...)` (`_cli`): one subprocess, one recorded
`run_skill_script` tool span, so SCOPE sees the call and lists ACCORD as activated. The session's state path goes in
the `$ACCORD_STATE` environment variable (the script reads it itself, `vendor/accord/accord_initiator.py:28`), never
as a `--state` argument, so the recorded `args[0]` is always the subcommand -- what SCOPE reads as the phase. The
vendored file itself is never modified, and nothing the bridge used to apply at load time runs inside that recorded
subprocess call any more:

Fix 1 used to be, "not applicable" is not a definition: the upstream receiver skill's GROUND/CLARIFY handler offers
"not applicable" as an example answer for a key term a role does not use, but the upstream merge (`build_glossary`)
used to cluster that answer with the real definitions, so a term only one role uses always came out `flagged`
instead of `agreed`. That merge now runs unpatched inside the recorded `glossary` call (the same `build_glossary` the
vendored script ships), so the fix had to move upstream of it, to where the "not applicable" text gets written in
the first place: the deployment's own note in the participants' GROUND prompt (`ioc_protocol/accord.py`'s
`GROUND_NOTE`) tells every agent to answer every key term with its own best definition and never with "not
applicable" (or any of its synonyms), so the situation `build_glossary` mishandled stops arising. `render_contract`
still leaves out any glossary entry marked `unused` (a backstop for a contract from before this deployment note
existed, or from a model that ignores it) exactly as it already did.

Fix 2 used to be, similarity by meaning (only with ACCORD_EMBEDDING=litellm): it plugged the proxy's embedding
model into the script's own `sim` object in place of the local MiniLM model the vendored script tries to load by
default (`sentence-transformers`, usually not installed in this image, so in practice the script's own plain-text
matching ran anyway). That seam only existed on an in-process module object the bridge loaded and patched itself
(`load_script`/`install_fixes`); the recorded `init` and phase-merge calls now run the vendored script as its own, separate
subprocess, which the bridge never loads as a module, so there is nothing left to plug the embedder into inside the
recorded call. It is dropped there, not replaced: `_cli` forces `ACCORD_EMBEDDING=off` in that subprocess's own
environment (text matching, the published default for every deployment that never set `ACCORD_EMBEDDING=litellm`
to begin with) rather than pass a bridge-only value ("litellm") through to the vendored script's own, unrelated
native reading of that same variable name, where it is not a known setting and reads as "on" -- which would
silently try the local MiniLM model the fix was written to avoid. `install_fixes`/`patch_not_applicable`/
`patch_similarity` and the `LiteLLMEmbedder` below are unused by `_cli` and by `_move_past_clarify` now (neither
`current_action` nor `_mark_issued`, all `_move_past_clarify` reads from its own separately loaded module, ever
calls `build_glossary` or `sim`, so installing the fixes there had no effect either way -- removed rather than
left as a no-op call). They stay only for `main()` below, a leftover manual entry point
(`python accord_runner.py <script> <args>`) this deployment's `_cli` no longer uses to run anything.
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
from contextlib import ExitStack
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from observability import record_turn, task_span, traced
from skill_calls import run_skill_script

logger = logging.getLogger("accord_runner")

_REPLY = re.compile(r'\A<accord-reply from="([A-Za-z0-9_-]{1,64})" id="([^"\n]{1,200})">\n(.*)\n</accord-reply>\s*\Z', re.S)
EMBED_LOG_PREFIX = "accord_embed:"
DEFAULT_EMBEDDING_MODEL = "azure/text-embedding-3-small"

# SCOPE groups the run by ACCORD's phases (CONVENE, FRAME, GROUND, VERIFY, LOCK): one `<group>.task` span each under
# `accord.task`. The script's own phase names map onto them: `frame_<n>` (one per objective clause) is FRAME, and
# `clarify` (asking again about a term the agents define alike but not the same) is the end of GROUND.
PHASE_GROUPS = {"convene": "convene", "frame": "frame", "ground": "ground", "clarify": "ground", "verify": "verify",
                "locked": "lock"}


# Recording a turn waits on the Observe SDK, which sends a topology event to the collector synchronously (~60 ms with
# SCOPE up, seconds of retries with it down). A turn slower than this many seconds stops live recording for the rest of
# the run: the remaining turns are recorded after it, under `accord.task`, so a slow or absent SCOPE never stalls ACCORD.
LIVE_TURN_BUDGET = float(os.getenv("OBSERVE_LIVE_TURN_BUDGET", "2") or 2)


def phase_group(phase: str) -> str:
    """The ACCORD phase a script phase (`convene`, `frame_0`, `clarify`, `locked`, ...) belongs to."""
    kind = (phase or "").split("_")[0]
    return PHASE_GROUPS.get(kind, kind or "accord")


class AccordCliError(Exception):
    """The merge script refused a command (`ok: false`); `hint` is its `next` line."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


# =========================================================================== the vendored merge script and its fixes

class AccordMergeError(Exception):
    """A phase merge the script refused: the run cannot go on (unlike a refused reply, which the agent retries)."""


# The script's phase subcommand that merges each completed phase (`frame_N` -> `frame`). CLARIFY re-grounds the
# ambiguous terms, which the script merges with `glossary` too.
MERGE_COMMAND = {"convene": "roster", "ground": "glossary", "clarify": "glossary", "verify": "verify"}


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
                names = list(dict.fromkeys(agents))
                entries.append({"term": term, "status": "agreed", "agents": [], "not_applicable": names, "unused": True,
                                "definition": f"Not used by any role (answered not applicable by: {', '.join(names)})."})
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


def roster_agents(contract: Optional[Dict[str, Any]], configured: Sequence[str]) -> List[str]:
    """CONCORD's participants: the agents the locked roster names, in the configured order (the first one reports the
    result). Without a contract or a roster, the configured agents."""
    named = {str(r.get("identity")) for r in (contract or {}).get("roster") or [] if r.get("identity")}
    picked = [a for a in configured if a in named]
    return picked or list(configured)


def render_contract(contract: Dict[str, Any], max_atoms: int = 12) -> str:
    """The locked Intent Contract as plain text for the CONCORD `context`: its four parts (paper: Roster, Problem
    Frame, Glossary, Verifiable Objective), then what is still flagged."""
    lines: List[str] = []
    roster = [r for r in contract.get("roster") or [] if r.get("identity")]
    if roster:
        lines.append("Roster (who takes part, and what each can check):")
        for r in roster:
            what = "; ".join(str(x) for x in (r.get("roles") or []) + (r.get("capabilities") or []))
            lines.append(f"- {r['identity']}: {what}" if what else f"- {r['identity']}")
    atoms = contract.get("problem_frame") or []
    if atoms:
        lines.append("Shared problem frame (agreed by the agents, with how many stated each):")
        for a in atoms[:max_atoms]:
            note = "" if a.get("support", 1) > 1 else " [stated by one agent only]"
            lines.append(f"- {a.get('text')}{note}")
    gloss = [g for g in (contract.get("glossary") or []) if g.get("term") and not g.get("unused")]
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
        # Called first thing inside run()'s span, before the bus cursor is taken (the bridge posts its SCOPE
        # session marker there, so the agents' turns nest under this phase and the run never reads it).
        self.announce: Optional[Callable[[], None]] = None
        # The initiator's own choices (`initiator_inputs.Initiator`): the GROUND key terms, nominated from the agents'
        # merged frame once FRAME has closed, and the VERIFY required knowledge and objective clauses, derived from
        # that frame. None: the fixed values given to run() are used throughout.
        self.initiator = None
        self._task, self._rk, self._oc, self._chosen = "", "[]", "[]", set()

    # ------------------------------------------------------------------ the merge script

    def _cli(self, *args: str) -> Dict[str, Any]:
        """Run one merge step of the vendored, unmodified `accord_initiator.py` as a recorded `run_skill_script`
        call. `args[0]` is the subcommand (`init` or a phase merge); the state path is never a `--state` argument, so it
        stays the first recorded argument, which is what SCOPE reads as the phase.

        `ACCORD_EMBEDDING` is forced to `off` in the subprocess's own environment: that name means something
        different to this vendored script (`on`/`off` its own local-MiniLM embedder) than it does to this
        deployment's now-removed load-time fix (`off`/`litellm`), and passing a bridge-only value such as
        `litellm` straight through would not disable the script's own embedder -- it is not one of the strings the
        script recognises as off, so the script would read it as "on" and try to load a local model that was never
        the intended embedder (see the module docstring, Fix 2). `off` is also the value every deployment that
        never opted into `ACCORD_EMBEDDING=litellm` already ran with, so this is no behaviour change for the common
        case.
        """
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        env = dict(os.environ, ACCORD_STATE=self.state_path, ACCORD_EMBEDDING="off")
        try:
            run = run_skill_script("l9-accord-initiator", self.script, list(args), env=env, python=self.python)
        except subprocess.TimeoutExpired as exc:
            raise AccordCliError(f"{args[0]} timed out after {exc.timeout}s")
        try:
            out = json.loads(run.stdout)
        except json.JSONDecodeError:
            raise AccordCliError(f"unreadable output (exit {run.exit_code}): {(run.stdout or run.stderr)[:300]}")
        if not out.get("ok"):
            raise AccordCliError(str(out.get("error", "error")), str(out.get("next", "")))
        return out["data"]

    def _initiator_choices(self, st: Dict[str, Any], mod) -> None:
        """Make the initiator's choice for the phase about to be requested, from what the agents have said so far.

        Called with the script's state locked, just before `current_action` builds the next requests: when GROUND is
        next, the key terms the GROUND request carries; when VERIFY is next, the required knowledge and objective
        clauses the VERIFY request carries and its merge checks against. Each choice is made once per run."""
        if self.initiator is None:
            return
        upcoming = mod._infer_phase_key(st)
        if upcoming == "ground" and "terms" not in self._chosen:
            self._chosen.add("terms")
            st["key_terms"] = list(self.initiator.key_terms(self._task, st.get("frame") or []))
        elif upcoming == "verify" and "checks" not in self._chosen:
            self._chosen.add("checks")
            knowledge, clauses = self.initiator.checks(self._task, st.get("frame") or [])
            st["required_knowledge"], st["objective_clauses"] = knowledge, clauses
            self._rk, self._oc = json.dumps(knowledge), json.dumps(clauses)

    def _move_past_clarify(self) -> Tuple[str, Dict[str, str]]:
        """Leave a CLARIFY that did not resolve every ambiguous term, and issue the VERIFY requests.

        The upstream self-driving `handle` infers the phase from its state, and while `clarify_terms` is non-empty it
        keeps answering "clarify" with nobody left to ask: it never reaches VERIFY. That happens when a term is still
        ambiguous after the clarification round. The term stays `flagged` in the glossary (and so in the contract); we
        record the fact as a defect, clear the pending list the way a resolved CLARIFY would, and ask the script for
        the next action. The vendored script itself is not modified.
        """
        from pathlib import Path
        mod = load_script(self.script, "accord_initiator_vendored")   # no install_fixes: current_action/_mark_issued
        with mod.locked_state(Path(self.state_path)) as st:           # below never call build_glossary or sim either
            left = sorted({str(c.get("term")) for c in st.get("clarify_terms") or []})
            st["clarify_terms"] = []
            st["defects"].append(f"clarify_unresolved: {', '.join(left)}")
            self._initiator_choices(st, mod)
            action = mod.current_action(st)
            mod._mark_issued(st, action["phase"], list(action["messages"]), action["messages"])
        logger.warning("ACCORD: CLARIFY left %s ambiguous; moving on to %s with the term(s) flagged", left, action["phase"])
        return action["phase"], action["messages"]

    def _script_module(self):
        """The vendored script imported in-process (once), for the per-reply bookkeeping `_record_reply` does."""
        if getattr(self, "_mod", None) is None:
            self._mod = load_script(self.script, "accord_initiator_vendored")
        return self._mod

    def _record_reply(self, agent: str, reply: str, rk: str, oc: str) -> Dict[str, Any]:
        """What the script's self-driving `handle` does with one reply, with its merge made visible.

        `handle` checks the reply (its delivery line, then its shape), stores it and, once every specialist has
        answered the phase, runs that phase's merge itself. SCOPE's AccordPhaseCoverage only sees the merge phases
        the recorded `run_skill_script` calls name in `args[0]`, so under `handle` every run read as `init` alone
        (20%) although every phase ran. Here the same checks and bookkeeping run in-process, through the script's
        own functions, and the merge is a recorded call of the script's own phase subcommand (`roster`, `frame`,
        `glossary`, `verify`), which performs the same merge on the same state. The next requests come from the
        script's `current_action`, as under `handle`; the returned dict has `handle`'s shape."""
        from pathlib import Path
        mod = self._script_module()
        path = Path(self.state_path)
        agent, reply = agent.strip(), (reply or "").strip()
        try:
            with mod.locked_state(path) as st:
                if st.get("locked_contract"):
                    return {"status": "LOCKED", "phase": "locked", "awaiting": [], "messages": {}}
                st["required_knowledge"], st["objective_clauses"] = json.loads(rk), json.loads(oc)
                phase_key = mod._infer_phase_key(st)
                mod.verify_reply_check(st, phase_key, agent, reply)
                if reply:
                    mod.validate_reply(st, phase_key, agent, reply)
                replies = st["handle_replies"].setdefault(phase_key, {})
                replies[agent] = reply
                pending_after = [a for a in st["specialists"] if a not in replies]
                raw = list(replies.values())
        except mod.AccordError as exc:
            raise AccordCliError(str(exc), mod._hint_for(str(exc)))
        extras = {} if pending_after else self._merge(phase_key, raw, rk, oc)
        with mod.locked_state(path) as st:
            self._initiator_choices(st, mod)
            action = mod.current_action(st)
            messages = {r: m for r, m in (action.get("messages") or {}).items() if not mod._is_issued(st, action["phase"], r)}
            if action.get("messages"):
                mod._mark_issued(st, action["phase"], list(messages), messages)
            if action["phase"] == "locked":
                return {"status": "LOCKED", "phase": "locked", "awaiting": [], "messages": {},
                        "locked_intent_contract": st.get("locked_contract"), **extras}
        return {"status": "SEND" if messages else "NONE", "phase": action["phase"],
                "awaiting": action.get("recipients", []), "messages": messages,
                "still_waiting_this_phase": pending_after, **extras}

    def _merge(self, phase_key: str, raw: List[str], rk: str, oc: str) -> Dict[str, Any]:
        """Run the completed phase's merge as the script's own subcommand (a recorded skill call)."""
        command = "frame" if phase_key.startswith("frame_") else MERGE_COMMAND.get(phase_key)
        if command is None:
            raise AccordMergeError(f"no merge command for ACCORD phase {phase_key!r}")
        args = [command, "--responses", json.dumps(raw)]
        if command == "verify":
            args += ["--required-knowledge", rk, "--objective-clauses", oc]
        try:
            data = self._cli(*args)
        except AccordCliError as exc:
            raise AccordMergeError(f"the {phase_key} merge ({command}) failed: {exc}")
        if phase_key in ("ground", "clarify"):
            # `handle` keeps the still-ambiguous terms for CLARIFY; the `glossary` subcommand only reports them.
            mod = self._script_module()
            from pathlib import Path
            with mod.locked_state(Path(self.state_path)) as st:
                st["clarify_terms"] = data.get("ambiguous") or []
        return data

    # ------------------------------------------------------------------ the run

    @traced("task", "accord")
    def run(self, task: str, key_terms: Sequence[str], required_knowledge: Sequence[str],
            objective_clauses: Sequence[str]) -> Dict[str, Any]:
        # SCOPE: `_run` opens one span per ACCORD phase inside this one and records every turn there as it happens:
        # each request, each reply (the specialists' included: only these carry the `<accord-delivery state check>`
        # line the agents' adapter adds after the model answers, which SCOPE's ACCORD metrics match replies to
        # requests by; the agents' own live spans hold the model's text) and the lock.
        return self._run(task, key_terms, required_knowledge, objective_clauses)

    def _run(self, task: str, key_terms: Sequence[str], required_knowledge: Sequence[str],
             objective_clauses: Sequence[str]) -> Dict[str, Any]:
        self._task, self._chosen = task, set()
        self._rk, self._oc = json.dumps(list(required_knowledge)), json.dumps(list(objective_clauses))
        if self.initiator is not None:
            key_terms = ()                                 # nominated from the agents' frame once FRAME closes
        if os.path.exists(self.state_path):
            os.remove(self.state_path)                    # one session per file; `init` resets it anyway
        if self.announce:
            self.announce()
        cursor = self.bus.last()
        transcript: List[Dict[str, str]] = []
        pending: Dict[Tuple[str, str], Dict[str, Any]] = {}   # (phase, agent) -> {text, sent, attempt, refusals}
        spans = ExitStack()                               # the open ACCORD phase span (SCOPE)
        trace = {"group": None, "prior": task, "index": 0, "live": True}
        deferred: List[Dict[str, Any]] = []               # turns left to record after the run (SCOPE was too slow)

        def enter(phase: str) -> None:
            """Close the previous phase's span and open this one's, then announce it, so the agents' own turns for
            this phase nest under it. Every phase starts here, before its first request goes out."""
            group = phase_group(phase)
            if group == trace["group"]:
                return
            spans.close()
            spans.enter_context(task_span(group, phase=phase))
            trace["group"] = group
            if self.announce:
                self.announce()

        def log_turn(entry: Dict[str, Any]) -> None:
            transcript.append(entry)
            if not trace["live"]:
                deferred.append(entry)
                return
            began = time.monotonic()
            trace["prior"] = record_turn(entry, trace["prior"], trace["index"])
            trace["index"] += 1
            if time.monotonic() - began > LIVE_TURN_BUDGET:
                trace["live"] = False
                logger.warning("SCOPE is slow to take spans; the rest of the ACCORD turns are recorded after the run")

        def issue(phase: str, agent: str, text: str, attempt: int = 0, refusals: int = 0) -> None:
            rid = f"{phase}:{agent}:{attempt}"
            self.bus.post(self.me, wrap_request(agent, rid, text))
            pending[(phase, agent)] = {"text": text, "sent": self.clock(), "attempt": attempt, "refusals": refusals}
            log_turn({"to": agent, "phase": phase, "request": text})

        def issue_all(phase: str, messages: Dict[str, str]) -> None:
            if messages:
                enter(phase)
            for agent, text in messages.items():
                issue(phase, agent, text)

        try:
            def fail(why: str, **extra: Any) -> Dict[str, Any]:
                logger.error("ACCORD failed: %s", why)
                return {"status": "failed", "error": why, "contract": None, "transcript": transcript, **extra}

            opened = self.clock()                             # when the run started, for SCOPE's cost window
            enter("convene")                                  # init's script run is what produces the CONVENE requests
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
                    log_turn({"from": agent, "phase": phase, "reply": body})
                    try:
                        out = self._record_reply(agent, body, self._rk, self._oc)
                    except AccordMergeError as exc:
                        return fail(str(exc))
                    except AccordCliError as exc:
                        if slot["refusals"] >= self.max_refusals:
                            return fail(f"{agent} could not give a valid {phase} reply: {exc}")
                        note = f"\n\nREFUSED: {exc}. Nothing was recorded.\nNEXT: {exc.hint or 'answer again in the shape the handler specifies.'}"
                        issue(phase, agent, slot["text"].split("\n\nREFUSED:")[0] + note, slot["attempt"] + 1, slot["refusals"] + 1)
                        continue
                    del pending[(phase, agent)]
                    if out.get("status") == "LOCKED":
                        enter("locked")
                        log_turn({"lock": out, "phase": "locked",                  # the kernel's own result, for SCOPE
                              "timing": {"started_at": opened, "locked_at": self.clock()}})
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
        finally:
            spans.close()                                 # the open phase span, however the run ends
            for entry in deferred:                        # under accord.task, after the run
                trace["prior"] = record_turn(entry, trace["prior"], trace["index"])
                trace["index"] += 1

# =========================================================================== command line (manual entry point)


def main(argv: Sequence[str]) -> int:
    """Run the vendored script's own command line with the fixes installed: argv = [script path, its arguments...].

    A manual entry point only -- `python accord_runner.py <script> <args>` -- kept for ad hoc use (e.g. trying the
    embedding fix by hand). `AccordRunner._cli` no longer invokes this as a subprocess: it runs `accord_initiator.py`
    itself, unpatched, through `run_skill_script` (see the module docstring)."""
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    module = load_script(argv[0])
    install_fixes(module)
    return module.main(list(argv[1:]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
