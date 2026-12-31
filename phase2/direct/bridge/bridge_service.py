from __future__ import annotations
import json
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from moltbook.summariser_module import LITELLM_URL, RETRYABLE_STATUS_CODES, env_agent_handles, summarize_for_moltbook
from protocols.initiator_inputs import Initiator, litellm_ask
from protocols.bus_client import HttpBus
from protocols.concord_script_runner import ConcordScriptRunner
from protocols.accord_runner import AccordRunner, render_contract, roster_agents
from tracing.observability import (DEFAULT_APP_NAME, INITIATOR, annotate, close_goal, current_session_id, goal_text, open_goal,
                           bridge_records_agent_turns, scope_marker, set_post_id, traced)
from moltbook.solver import calculate_answer
from tracing import turn_text
from tracing.protocol_turns import ACCORD, CONCORD, ProtocolTurns


def _log_verification(challenge_text: str, answer: Any, result: str) -> None:
    """Append every Moltbook challenge + answer + outcome to a JSONL file, so failed challenges
    can be added to tests/test_solver.py. Never raises."""
    path = os.getenv("VERIFY_LOG_PATH") or os.path.join(
        os.path.dirname(os.getenv("BRIDGE_STATE_PATH", "bridge_state.json")) or ".", "verification_log.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": utc_now(), "challenge_text": challenge_text,
                                 "answer": answer, "result": result}) + "\n")
    except Exception as exc:
        print(f"[MATH VERIFIER] could not write {path}: {exc}")


# Failed verification challenges in a row after which an account stops posting (Moltbook suspends it at 10).
MAX_VERIFY_FAILURES = 8


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class BridgeConfig:
    moltbook_base_url: str = "https://www.moltbook.com/api/v1"
    moltbook_api_key: str = ""
    submolt_name: str = "secure-dev-logic"
    submolt_display_name: str = "Private Agent Logic Exchange"
    submolt_description: str = "A restricted room for back-end multi-agent synchronization."

    # CONCORD: the bus is the broadcast channel, the bridge is the initiator.
    bus_url: str = ""
    concord_sender_id: str = "bridge"
    # Named so the 0.2 script's `-<8hex>.json` suffix lands on `concord-state-<8hex>.json`, the exact pattern
    # SCOPE's cognition-protocols metrics source matches to find this run's state_id.
    concord_state_path: str = "concord-state.json"
    concord_satisfaction_threshold: str = "0.6"
    concord_budget: int = 5                  # repair rounds before BEST_EFFORT
    # Must exceed the slowest agent turn (Hermes' own `ask_timeout`, default 240s); 300 gives it margin.
    concord_timeout_seconds: int = 300       # ConcordScriptRunner's reply_timeout: bus silence before mark-missing
    # ACCORD (optional pre-step): the agents first establish shared intent; the locked Intent Contract goes
    # into the CONCORD `context`. Off by default.
    accord_enabled: bool = False
    accord_state_path: str = "accord_state.json"
    accord_reply_timeout_seconds: int = 300
    accord_key_terms: Tuple[str, ...] = ("out-of-pocket cost", "scholarship renewal", "job placement", "campus life")
    accord_required_knowledge: Tuple[str, ...] = (
        "Total yearly out-of-pocket cost of each option after scholarships and aid",
        "Scholarship renewal conditions and the emergency fund or safety net available",
        "Internship access and job placement outcomes of each option",
        "Campus life, community and student wellbeing at each option",
    )
    accord_objective_clauses: Tuple[str, ...] = (
        "The student can afford the chosen option every year without heavy debt",
        "The chosen option gives realistic internship and job prospects",
        "The chosen option supports the student's campus life and wellbeing",
        "Scholarship terms and a safety net protect the student if something goes wrong",
    )
    concord_x_reject: str = ("the student ends up with heavy debt, no internship or job prospects, no support or community "
                             "on campus, and loses the scholarship or has no safety net when something goes wrong")
    concord_x_ideal: str = ("the student has little or no debt, strong internship and job placement, a supportive campus "
                            "life, and secure scholarship renewal terms with an emergency fund")

    state_path: str = "bridge_state.json"
    negotiation_timeout_seconds: int = 1500

    litellm_api_key: str = ""
    litellm_model: str = "azure/gpt-4o-mini"

    agent_handles: Tuple[str, ...] = (
        "financeguard",
        "careermax",
        "studentlife",
        "riskanalyst",
    )

    scenario_facts: str = ""
    # The initiator's own choices (initiator_inputs.py). "from_agents": derived from the agents' merged frame
    # and locked contract, falling back to the fixed values above; "fixed": always the fixed values.
    initiator_inputs: str = "from_agents"


class BridgeState:
    def __init__(self, path: str):
        self.path = Path(path)
        self.data = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"processed_topics": {}, "submolts": {}}

    def save(self) -> None:
        """Write to a temporary file beside the state, flush it to disk, then rename it over the state: a crash or a
        Docker shutdown mid-write leaves the old file whole, never an empty or half-written one (an empty state file
        made the watcher treat every recent post as new)."""
        text = json.dumps(self.data, indent=2, sort_keys=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def has_seen_topic(self, post_id: str) -> bool:
        return str(post_id) in self.data.setdefault("processed_topics", {})

    def needs_run(self, post_id: str) -> bool:
        """True for a new topic, and once more for one whose first run was cut short by an error or a restart. A run
        cut short while publishing is not repeated: its comments may already be public."""
        entry = self.get_topic(post_id)
        return not self.has_seen_topic(post_id) or (
            entry.get("attempts") == 1
            and entry.get("status") in ("picked", "negotiating", "kickoff_posted", "negotiated"))

    def mark_topic(self, post_id: str, **updates: Any) -> None:
        entry = self.data.setdefault("processed_topics", {}).setdefault(str(post_id), {})
        entry.update(updates)
        entry["updated_at"] = utc_now()
        self.save()

    def mark_submolt(self, name: str, data: Dict[str, Any]) -> None:
        self.data.setdefault("submolts", {})[name] = data
        self.save()

    def get_topic(self, post_id: str) -> Dict[str, Any]:
        return self.data.setdefault("processed_topics", {}).get(str(post_id), {})

    def add_scope_session(self, post_id: str, session_id: Optional[str]) -> None:
        """Remember a SCOPE session that negotiated this post (one per run, oldest first)."""
        if not session_id:
            return
        entry = self.data.setdefault("processed_topics", {}).setdefault(str(post_id), {})
        sessions = entry.setdefault("scope_sessions", [])
        if session_id not in sessions:
            sessions.append(session_id)
        entry["updated_at"] = utc_now()
        self.save()


class MaybePosted(RuntimeError):
    """A write got no clear answer: Moltbook may have published it, so it must not be sent again."""


class NotFound(RuntimeError):
    """Moltbook answered 404."""


class MoltbookClient:
    MAX_RETRIES = 5
    BASE_DELAY = 1
    MAX_DELAY = 60

    def __init__(self, api_key: str, base_url: str = "https://www.moltbook.com/api/v1", verify_ssl: bool = True,
                 account: str = "bridge", state: Optional[BridgeState] = None):
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        self.account, self.state = account, state
        self.read_only = False                       # True: `process --no-publish`
        # Kept in the bridge state: a new client is made for every agent reply, and the bridge restarts.
        self.consecutive_verify_failures = state.data.get("verify_failures", {}).get(account, 0) if state else 0

    def _record_verification(self, ok: bool) -> None:
        self.consecutive_verify_failures = 0 if ok else self.consecutive_verify_failures + 1
        if not ok:
            print(f"   [!] Verification failed. In a row for {self.account}: "
                  f"{self.consecutive_verify_failures}/{MAX_VERIFY_FAILURES}")
        if self.state:
            self.state.data.setdefault("verify_failures", {})[self.account] = self.consecutive_verify_failures
            self.state.save()

    def _check_breaker(self) -> None:
        """Called before posting: a comment posted without an answer to its challenge is one more failure."""
        if self.consecutive_verify_failures >= MAX_VERIFY_FAILURES:
            raise RuntimeError(
                f"CIRCUIT BREAKER: {MAX_VERIFY_FAILURES} failed verifications in a row for the account "
                f"'{self.account}'. It posts nothing more, because Moltbook suspends an account at 10. Once the cause is "
                f"fixed, set verify_failures.{self.account} to 0 in the bridge state file.")

    def _request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None, json_body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        publishes = method != "GET" and path != "/verify"      # a second copy would be public
        unclear = f"Moltbook {method} {path} got no clear answer, so it may have been posted. Not sent again; look at Moltbook first"
        for attempt in range(self.MAX_RETRIES):
            try:
                res = requests.request(
                    method,
                    url,
                    headers=self.headers,
                    params=params or {},
                    json=json_body,
                    verify=self.verify_ssl,
                    timeout=30,
                )
                status: Any = res.status_code
                print(f"MOLTBOOK {method} {path} (Attempt {attempt+1}) - Status: {status}")
                if status < 400:
                    return res.json()
            except requests.RequestException as exc:           # also an answer that is not JSON
                if publishes:
                    raise MaybePosted(f"{unclear}: {exc}") from exc
                # A timeout has already waited 30 s, and /verify takes one answer only: neither is tried again.
                if method != "GET" or isinstance(exc, requests.Timeout) or not isinstance(exc, requests.ConnectionError):
                    raise
                status = type(exc).__name__
            else:
                if publishes and (status >= 500 or status == 408):
                    raise MaybePosted(f"{unclear}: {status} {res.text}")
                if status not in RETRYABLE_STATUS_CODES:
                    raise (NotFound if status == 404 else RuntimeError)(f"Moltbook {method} failed {status}: {res.text}")

            if attempt < self.MAX_RETRIES - 1:
                temp = min(self.MAX_DELAY, self.BASE_DELAY * (2 ** attempt))  # exp backoff
                delay = (temp / 2) + random.uniform(0, temp / 2)             # equal jitter
                print(f"Moltbook {method} rate limited/unavailable "
                      f"[Attempt {attempt+1}] Status {status}. Retrying in {delay:.2f}s...")
                time.sleep(delay)

        raise RuntimeError(
            f"Moltbook {method} failed after {self.MAX_RETRIES} retries "
            "due to rate limiting or server errors."
        )

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._request("GET", path, params=params)

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        # A simulated roster (AGENT_HANDLES, e.g. personas rebuilt from other agents' posts) must never reach
        # Moltbook: a "consensus" posted from it would speak for agents that never agreed to anything.
        if env_agent_handles():
            raise RuntimeError(f"Moltbook write to {path} refused: AGENT_HANDLES is set (simulated roster, no publishing)")
        if self.read_only:
            raise RuntimeError(f"Moltbook write to {path} refused: this run publishes nothing (--no-publish)")
        return self._request("POST", path, json_body=payload)

    def create_submolt(self, name: str, display_name: str, description: str) -> Dict[str, Any]:
        return self._post("/submolts", {"name": name, "display_name": display_name, "description": description})

    def get_submolt(self, name: str) -> Dict[str, Any]:
        return self._get(f"/submolts/{name}")

    def ensure_submolt(self, name: str, display_name: str, description: str) -> Dict[str, Any]:
        try:
            data = self.get_submolt(name)
            print(f"SubMolt exists: {name}")
            return data
        except NotFound as get_exc:                  # any other failure says nothing about whether it exists
            print(f"SubMolt lookup failed, trying create: {get_exc}")
            try:
                data = self.create_submolt(name, display_name, description)
                print(f"SubMolt created: {name}")
                return data
            except Exception as create_exc:
                # If create races with an existing SubMolt, one final get is useful.
                print(f"SubMolt create failed, retrying get: {create_exc}")
                return self.get_submolt(name)

    def verify_content(self, verification: Dict[str, Any]) -> Dict[str, Any]:
        challenge_text = verification.get("challenge_text", "")
        v_code = verification.get("verification_code")

        final_answer = calculate_answer(challenge_text)
        if final_answer is None:
            _log_verification(challenge_text, None, "no answer found")
            self._record_verification(False)      # an unanswered challenge expires, which Moltbook counts as a failure
            raise RuntimeError("no answer found for the verification challenge")
        print(f"\n[MATH VERIFIER] Solver calculated: {final_answer:.2f}")

        # ONE-SHOT API SUBMISSION
        try:
            response = self._post("/verify", {
                "verification_code": v_code,
                "answer": f"{final_answer:.2f}",
            })
            # Reset the consecutive failure counter on a successful 200 OK
            self._record_verification(True)
            _log_verification(challenge_text, final_answer, "verified")
            return response

        except Exception as e:
            _log_verification(challenge_text, final_answer, f"failed: {str(e)[:200]}")
            self._record_verification(False)
            raise

    @traced("tool", "moltbook_list_posts")
    def list_submolt_posts(self, submolt_name: str, limit: int = 20) -> List[Dict[str, Any]]:
        data = self._get(f"/submolts/{submolt_name}/feed?sort=new&limit={limit}")
        return data.get("posts", [])

    @traced("tool", "moltbook_get_post")
    def get_post(self, post_id: str) -> Dict[str, Any]:
        """One post with its full text (the feed gives only the first 500 characters of `content`)."""
        data = self._get(f"/posts/{post_id}")
        return data.get("post") or {}

    @traced("tool", "moltbook_create_post")
    def create_post(self, submolt_name: str, title: str, content: str) -> str:
        self._check_breaker()
        data = self._post("/posts", {
            "submolt_name": submolt_name,
            "title": title,
            "content": content,
        })
        post = data.get("post", {})
        if post.get("verification_status") == "pending" and post.get("verification"):
            try:
                self.verify_content(post["verification"])
            except Exception as e:
                print(f"WARN: Post created but verification challenge failed: {e}")

        return str(post.get("id"))

    @traced("tool", "moltbook_comment")
    def comment_on_post(self, post_id: str, content: str, parent_id: Optional[str] = None) -> Dict[str, Any]:
        """Supports hierarchical child replies with robust challenge extraction."""
        payload = {"content": sanitize_public_text(content)}
        if parent_id:
            payload["parent_id"] = str(parent_id)

        self._check_breaker()
        data = self._post(f"/posts/{post_id}/comments", payload)
        # Extract verification challenge from any known response structure
        comment = data.get("comment", {}) if isinstance(data.get("comment"), dict) else {}
        verification = (
            data.get("verification")
            or comment.get("verification")
            or (data if "verification_code" in data else None)
        )
        status = data.get("verification_status") or comment.get("verification_status")
        print(f"MOLTBOOK comment on {post_id}: id={self.comment_id(data) or '?'} "
              f"status={status or '?'} parent={parent_id or '-'}")

        if verification and "verification_code" in verification:
            # Isolate verification failures from crashing the caller
            try:
                self.verify_content(verification)
            except Exception as e:
                data["verification_failed"] = True
                print(f"WARN: Comment pending but verification failed natively: {e}")
        elif status == "pending":
            data["verification_failed"] = True
            print(f"WARN: Comment pending verification but missing payload structure: {data}")
        return data

    @staticmethod
    def comment_id(data: Dict[str, Any]) -> str:
        """Comment id from a create-comment response (shape varies), or ''."""
        comment = data.get("comment") if isinstance(data.get("comment"), dict) else {}
        return str(comment.get("id") or data.get("id") or data.get("comment_id") or "")

    def comment_is_visible(self, post_id: str, comment_id: str) -> bool:
        """True if the comment shows in the post's public comment list (replies included)."""
        data = self._get(f"/posts/{post_id}/comments", params={"limit": 100})

        def walk(items: List[Dict[str, Any]]) -> bool:
            return any(str(c.get("id")) == comment_id or walk(c.get("replies") or []) for c in items)

        return walk(data.get("comments", []))

    def wait_until_visible(self, post_id: str, comment_id: str, wait_seconds: int = 6, poll_seconds: int = 6,
                           max_wait_seconds: int = 60) -> int:
        """Seconds until the comment shows on the post, or 0 if it never does. Moltbook shows a new comment only after
        a delay, so poll before deciding it is missing."""
        waited, step = 0, wait_seconds
        while waited < max_wait_seconds:
            time.sleep(step)
            waited, step = waited + step, poll_seconds
            try:
                if self.comment_is_visible(post_id, comment_id):
                    return waited
            except Exception as exc:
                print(f"WARN: could not read the comments of {post_id}: {exc}")
        return 0

    def went_public(self, post_id: str, data: Dict[str, Any], wait_seconds: int = 6) -> bool:
        """True if the comment of this create-comment response passed its verification and shows on the post."""
        cid = self.comment_id(data)
        return bool(cid and not data.get("verification_failed")
                    and self.wait_until_visible(post_id, cid, wait_seconds))

    @traced("tool", "moltbook_kickoff")
    def post_kickoff(self, post_id: str, content: str) -> Dict[str, Any]:
        """Post the 'negotiation started' comment once and report whether it shows. It is never sent again: not visible,
        or not readable, does not mean not posted. Never raises: a missing kickoff must not stop the negotiation."""
        data: Dict[str, Any] = {}
        try:
            data = self.comment_on_post(post_id, content)
            cid = self.comment_id(data)
            if not cid:
                print(f"[KICKOFF] no comment id in the response (keys: {sorted(data)}); cannot check it")
                return data
            waited = self.wait_until_visible(post_id, cid)
            print(f"[KICKOFF] comment {cid} " + (f"is visible on the post (after ~{waited}s)" if waited
                                                 else "was accepted but does not show on the post; not sent again"))
        except Exception as exc:
            print(f"[KICKOFF] not posted, or unclear: {exc}")
        return data


FORBIDDEN_PUBLIC_PATTERNS = [
    r"</?(?:accord|concord)-[a-z-]+[^>]*>",
    r"\brun_id=\"[0-9a-f-]{36}\"",
    r"authorization[:=]\s*bearer\s+\S+",
    r"moltbook_sk_[A-Za-z0-9_\-]+",
    r"\bsk-[A-Za-z0-9_\-]{16,}",
    r"api[_\- ]?key\s*[:=]\s*\S+",
    # After "password:" only a value that looks like one: it has a digit or a symbol, or it ends the line.
    r"[\w-]*(?:password|passwd|pwd)[\"']?[ \t]*(?:=(?!=)[ \t]*\S+|:[ \t]*(?:(?=\S*[\d@#$%^&*_+=])\S{6,}|\S+[^\s.,;!?](?=[ \t]*(?:\n|\Z))))",
    r"\b(?-i:AKIA|ASIA)(?-i:[0-9A-Z]{16})\b",
    r"secret[_\- ]?(?:access[_\- ]?)?key[\"']?\s*(?:[:=]|is)\s*[\"']?[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])",
    r"traceback \(most recent call last\)",
]


def sanitize_public_text(text: str) -> str:
    clean = text.strip()
    for pattern in FORBIDDEN_PUBLIC_PATTERNS:
        clean = re.sub(pattern, "[internal detail omitted]", clean, flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", clean)


def author_name(topic: Dict[str, Any]) -> str:
    """The post's author as Moltbook gives it: a name, or an object holding one."""
    author = topic.get("author") or topic.get("author_name") or ""
    return str((author.get("name") if isinstance(author, dict) else author) or "")


def brief_text(cfg: BridgeConfig) -> str:
    """What the agents are told besides the post itself."""
    facts = cfg.scenario_facts.strip()
    return "\n".join(([f"Fixed facts: {facts}"] if facts else []) + [RUN_BRIEF])


RUN_BRIEF = ("Reach one practical recommendation. The options and figures in the scenario are the only facts that exist; "
             "there is no outside party to ask.")


def build_concord_context(topic: Dict[str, Any], cfg: BridgeConfig) -> str:
    """The problem statement of the run (`context` of <concord-init>). Each agent's lens comes from its own SOUL.md;
    CONCORD supplies no criteria, so this carries only the topic and the fixed facts every agent must work from."""
    title = topic.get("title") or topic.get("name") or "Moltbook topic"
    body = topic.get("content") or topic.get("body") or topic.get("text") or ""
    parts = [f"Moltbook topic: {title}", f"Scenario: {body}".strip()]
    parts.append(brief_text(cfg))
    return "\n".join(p for p in parts if p)


def publish_complete(summary: Dict[str, Any]) -> bool:
    """True only if the consensus summary and every agent reply show on the Moltbook post."""
    p = (summary or {}).get("published") or {}
    return bool(p.get("root")) and not p.get("failed_replies")


def kickoff_comment(session: Optional[Dict[str, Any]] = None, rerun: bool = False) -> str:
    """Kickoff comment. It carries the negotiation session id and the UTC start time so the text is
    unique per post (Moltbook may hide repeated identical comments) and readers can match it to a run."""
    sid = str((session or {}).get("coordination_session_id") or "")[:8]
    ref = f" (session {sid}, started {utc_now()})" if sid else f" (started {utc_now()})"
    tail = ("A public-safe summary will be posted only if the session reaches consensus."
            if rerun else "A public-safe summary will be posted here after the group converges.")
    return sanitize_public_text(f"""
AI negotiation started{ref}.

Four agents are reviewing this topic from finance, career value, student experience, and risk perspectives. {tail}
""")


def build_concord_runner(cfg: BridgeConfig, bus) -> ConcordScriptRunner:
    """The CONCORD runner: the upstream concord-initiator 0.2 script, driven as a subprocess."""
    return ConcordScriptRunner(
        bus, cfg.agent_handles, me=cfg.concord_sender_id,
        state_path=cfg.concord_state_path, overall_timeout=cfg.negotiation_timeout_seconds)


class MoltbookConcordBridge:
    def __init__(self, cfg: BridgeConfig):
        if not cfg.moltbook_api_key:
            raise ValueError("MOLTBOOK_API_KEY is required")
        if not cfg.bus_url:
            raise ValueError("BUS_URL is required")
        self.cfg = cfg
        self.state = BridgeState(cfg.state_path)
        self.moltbook = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url, state=self.state)
        self.concord = build_concord_runner(cfg, HttpBus(cfg.bus_url))
        self.accord = (AccordRunner(HttpBus(cfg.bus_url), cfg.agent_handles, state_path=cfg.accord_state_path,
                                    me=cfg.concord_sender_id, reply_timeout=cfg.accord_reply_timeout_seconds,
                                    overall_timeout=cfg.negotiation_timeout_seconds)
                       if cfg.accord_enabled else None)
        if not os.getenv("ACCORD_ENABLED", "").strip():
            print("WARN: ACCORD_ENABLED is not set in .env, so ACCORD is off and only CONCORD runs. Set it to true or false.")
        self.initiator_ask = (litellm_ask(cfg.litellm_api_key, cfg.litellm_model, LITELLM_URL)
                              if cfg.litellm_api_key else None)
        for runner in (self.concord, self.accord):   # each phase re-announces the SCOPE session from its own span
            if runner is not None:
                runner.announce = self._announce_scope

    def ensure_submolt(self) -> Dict[str, Any]:
        data = self.moltbook.ensure_submolt(
            self.cfg.submolt_name,
            self.cfg.submolt_display_name,
            self.cfg.submolt_description,
        )
        self.state.mark_submolt(self.cfg.submolt_name, data)
        return data

    def find_new_topics(self, limit: int = 20) -> List[Dict[str, Any]]:
        posts = self.moltbook.list_submolt_posts(self.cfg.submolt_name, limit=limit)
        return [p for p in posts if p.get("id") and self.state.needs_run(str(p["id"]))]

    def with_full_text(self, topic: Dict[str, Any]) -> Dict[str, Any]:
        """`topic` with the post's full text. The submolt feed cuts `content` to 500 characters, which dropped the
        asker's own goals from longer posts; on any failure the feed's copy is used and the cut is reported."""
        try:
            full = self.moltbook.get_post(str(topic["id"]))
        except Exception as exc:  # the run still goes ahead on the feed's text
            print(f"WARN: could not fetch the full post {topic['id']} ({exc}); using the feed's copy "
                  f"({len(topic.get('content') or '')} characters)")
            return topic
        content = full.get("content") or ""
        return dict(topic, content=content) if len(content) > len(topic.get("content") or "") else topic

    def process_topic_by_id(self, post_id: str):
        return self.process_topic(self.get_topic_by_id(post_id, limit=50))

    @traced("agent", INITIATOR, redact=("on_started",))
    def negotiate(self, topic: Dict[str, Any], on_started=None) -> Dict[str, Any]:
        """ACCORD (optional) then CONCORD for `topic`; blocks until the run ends. Returns the payload the summariser
        reads; only `status == "session_complete"` (CONCORD outcome SUCCESS) is published.

        With SCOPE tracing on, the run's SCOPE session is announced on the bus and closed after the protocols
        end. It runs as the bridge's own agent span (`moltbook_bridge`): the SDK stamps `ioa_observe.agent.span_id`
        only on spans inside an `@agent` span, which is how SCOPE links the protocol scripts' tool calls to it.
        Like the moderator of SCOPE's trip-planner example, it takes the question and gives the answer in plain text:
        the span's input is the post, its output the outcome, not the call's arguments and payload as JSON."""
        sid = current_session_id()
        if sid:
            self._announce_scope()
        goal = goal_text(topic)
        open_goal(goal)
        try:
            payload = self._negotiate(topic, on_started)
            has_result = bool((payload.get("plan") or {}).get("winning_candidate"))
            # A CONCORD result is already the run's last model call (the runner's closing turn); a failure is not.
            close_goal(self.outcome_text(payload), "" if has_result else goal)
            return payload
        finally:
            if sid:
                self._post_scope_line(f"[scope-session-end: {sid}]")

    def outcome_text(self, payload: Dict[str, Any]) -> str:
        """How the negotiation ended, in plain text: CONCORD's result with the winning recommendation, or why there
        is none."""
        plan = payload.get("plan") or {}
        if plan.get("winning_candidate"):
            return turn_text.concord_result_text(plan, self.cfg.concord_satisfaction_threshold)
        reason = (payload.get("session") or {}).get("reason")
        if isinstance(reason, dict):
            reason = reason.get("reason")
        return "The agents reached no recommendation" + (f": {reason}" if reason else ".")

    def _announce_scope(self) -> None:
        """Post the SCOPE marker of the active span (no-op when tracing is off)."""
        marker = scope_marker()
        if marker:
            self._post_scope_line(marker)

    def topology(self) -> Dict[str, Any]:
        """Who talks to whom, as SCOPE's `gen_ai.ioa.graph` ({nodes, edges}). Node ids are the agent ids SCOPE
        records. A star: the bridge is the ACCORD and CONCORD initiator; the specialists never address one
        another directly (in CONCORD they rate each other's proposals on the bus, noted in the edge labels
        instead of a mesh). The summariser is a tool the bridge calls, not an agent, so it is not a node."""
        agents = list(self.cfg.agent_handles)
        roles = {
            INITIATOR: "The Moltbook bridge: ACCORD and CONCORD initiator; runs the broadcast bus the agents talk on",
        }
        if bridge_records_agent_turns():   # the protocols' own steps are turns of their own (protocol_turns.py)
            roles.update({ACCORD: "ACCORD's own steps: merges what the agents say and locks the shared intent",
                          CONCORD: "CONCORD's own steps: collects proposals and ratings and states the result"})
        roles.update({h: f"Hermes specialist agent {h} (ioc_protocol participant)" for h in agents})
        nodes = {n: {"id": n, "name": n, "data": d, "metadata": None} for n, d in roles.items()}
        edges = []
        if bridge_records_agent_turns():
            pairs = [(INITIATOR, ACCORD), (ACCORD, CONCORD)] + [e for h in agents for p in (ACCORD, CONCORD) for e in ((p, h), (h, p))]
            edges = [{"source": a, "target": b, "conditional": False, "data": "requests and replies of the protocol"} for a, b in pairs]
            return {"nodes": nodes, "edges": edges}
        for h in agents:
            edges.append({"source": INITIATOR, "target": h, "conditional": False,
                          "data": "ACCORD phase requests; CONCORD init (broadcast bus)"})
            edges.append({"source": h, "target": INITIATOR, "conditional": False,
                          "data": "ACCORD replies; CONCORD proposal, ratings of the others' proposals, result"})
        return {"nodes": nodes, "edges": edges}

    def declare_topology(self) -> None:
        """Put the topology on the active graph span, so SCOPE draws it instead of guessing hand-offs from call
        order. SCOPE finds it by the graph span's own `application_id`, set only on `session.start`."""
        annotate(**{"gen_ai.ioa.graph": json.dumps(self.topology()),
                    "application_id": os.getenv("OBSERVE_APP_NAME") or DEFAULT_APP_NAME})

    def _post_scope_line(self, text: str) -> None:
        try:
            HttpBus(self.cfg.bus_url).post(self.cfg.concord_sender_id, text)
        except Exception as exc:  # telemetry must never break the pipeline
            print(f"WARN: SCOPE session line not posted to the bus: {exc}")

    def _negotiate(self, topic: Dict[str, Any], on_started=None) -> Dict[str, Any]:
        cfg = self.cfg
        context = build_concord_context(topic, cfg)
        initiator = Initiator(cfg, self.initiator_ask)       # its choices come from what the agents say
        accord_info: Optional[Dict[str, Any]] = None
        participants = list(cfg.agent_handles)
        callback = on_started
        # The run's turns in SCOPE when the bridge records them (SCOPE_AGENT_TURNS=bridge): one record for both protocols,
        # so CONCORD's turns hold what ACCORD locked. It opens with the post, then what else the agents are told.
        goal = goal_text(topic)
        turns = ProtocolTurns(goal or context, author_name(topic), brief_text(cfg) if goal else "")
        self.concord.turns = turns
        if self.accord is not None:
            self.accord.turns = turns
            if on_started:
                on_started(f"accord-{int(time.time())}")      # kickoff comment goes up before the (long) ACCORD phase
                callback = None
            self.accord.initiator = initiator
            accord_info = self.accord.run(context, cfg.accord_key_terms, cfg.accord_required_knowledge,
                                          cfg.accord_objective_clauses)
            participants, error = [], accord_info.get("error")
            if accord_info["status"] == "locked":
                try:                                     # the paper: the locked roster says who takes part
                    participants = roster_agents(accord_info["contract"], cfg.agent_handles)
                except ValueError as exc:
                    error = str(exc)
                    print(f"ACCORD failed: {error}")
            if not participants:
                return {"topic": topic, "protocol": "ACCORD", "status": "accord_failed_no_public_summary",
                        "plan": None, "messages": [], "expected_agents": list(cfg.agent_handles),
                        "session": {"state": "ACCORD_FAILED", "reason": error}, "context": context,
                        "initiator_inputs": initiator.choices}
            context += "\n\nIntent agreed by the agents before negotiating (ACCORD):\n" + render_contract(accord_info["contract"])
        # ConcordScriptRunner's params are "tau" (the 0.2 script's --satisfaction-threshold flag) and
        # "reply_timeout" (seconds of bus silence before mark-missing; the 0.2 script has no retry knob).
        contract = accord_info["contract"] if accord_info else None
        x_reject, x_ideal = initiator.anchors(contract)
        payload = self.concord.run(
            topic, context, x_reject, x_ideal,
            params={"tau": cfg.concord_satisfaction_threshold, "B": cfg.concord_budget,
                    "reply_timeout": cfg.concord_timeout_seconds},
            on_started=callback, agents=participants)
        if accord_info is not None:
            payload["accord_contract"] = accord_info["contract"]
        payload["initiator_inputs"] = initiator.choices
        return payload

    @traced("graph", "moltbook_topic_negotiation", session=True)
    def process_topic(self, topic: Dict[str, Any]) -> Dict[str, Any]:
        post_id = str(topic["id"])
        self.link_scope_session(post_id)
        topic = self.with_full_text(topic)
        self.declare_topology()
        before = dict(self.state.get_topic(post_id))      # filled when an earlier run was cut short
        self.state.mark_topic(post_id, status="picked", topic=topic, attempts=before.get("attempts", 0) + 1)
        sent = before.get("kickoff_sent") or before.get("status") in ("kickoff_posted", "negotiated")   # the status: older state files
        return self._run_topic(post_id, topic, kickoff=not sent,
                               payload=before.get("session_result") if before.get("status") == "negotiated" else None)

    def _run_topic(self, post_id: str, topic: Dict[str, Any], *, rerun: bool = False, kickoff: bool = True,
                   publish: bool = True, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Kickoff comment, negotiation, summary and publishing for one picked topic; returns its state entry.
        `payload`: the saved result of an earlier run, so the agents need not negotiate again."""
        prefix = "rerun_" if rerun else ""

        def on_started(run_id: str) -> None:
            session = {"coordination_session_id": run_id}
            # Saved before the comment is sent: a restart from here on must not post a second one.
            self.state.mark_topic(post_id, status=prefix + ("kickoff_posted" if kickoff else "negotiating"), concord_run=session,
                                  **({"kickoff_sent": True} if kickoff else {}), **({"last_rerun_at": utc_now()} if rerun else {}))
            if kickoff:
                self.moltbook.post_kickoff(post_id, kickoff_comment(session, rerun=rerun))

        payload = payload or self.negotiate(topic, on_started=on_started)
        if payload.get("status") != "session_complete":
            self.state.mark_topic(post_id, status=payload.get("status"), final_summary=None, session_result=payload)
            print("Session did not complete; no final Moltbook summary was published.")
            return self.state.get_topic(post_id)

        self.state.mark_topic(post_id, status=f"{prefix}negotiated", session_result=payload)
        summary = self.summarize_phase(payload)
        status = "complete_not_published"
        if publish:
            self.state.mark_topic(post_id, status=f"{prefix}publishing")
            summary = self.publish_summarized_result(post_id, payload, summary)
            status = "final_posted" if publish_complete(summary) else "publish_incomplete"
        self.state.mark_topic(post_id, status=prefix + status, final_summary=summary, session_result=payload)
        return self.state.get_topic(post_id)

    def link_scope_session(self, post_id: str) -> None:
        """Tie this run's SCOPE session to the Moltbook post: every span carries `moltbook.post.id` (the agents'
        too, through the marker), and the bridge state lists the post's sessions under `scope_sessions`."""
        set_post_id(post_id)
        session_id = current_session_id()
        if session_id:
            self.state.add_scope_session(post_id, session_id)
            print(f"SCOPE session {session_id} <- Moltbook post {post_id}")

    def get_topic_by_id(self, post_id: str, limit: int = 100):
        # A simulated roster replays a thread from any submolt (scenarios/), so read the post by id first. The stock
        # roster only takes posts of its own submolt: from the feed, or by id when the feed no longer lists the post.
        if env_agent_handles():
            try:
                post = self.moltbook.get_post(post_id)
            except RuntimeError:
                post = {}
            if str(post.get("id")) == str(post_id):
                return post
        posts = self.moltbook.list_submolt_posts(self.cfg.submolt_name, limit=limit)
        for topic in posts:
            if str(topic.get("id")) == str(post_id):
                return topic
        try:
            post = self.moltbook.get_post(post_id)
        except NotFound:
            raise ValueError(f"Moltbook has no post {post_id}") from None
        submolt = post.get("submolt") or post.get("submolt_name")
        submolt = submolt.get("name") if isinstance(submolt, dict) else submolt
        if str(post.get("id")) == str(post_id) and submolt == self.cfg.submolt_name:
            return post
        raise ValueError(f"post {post_id} is in the submolt {submolt!r}; the bridge only answers posts in {self.cfg.submolt_name!r}")

    @traced("graph", "moltbook_topic_negotiation", session=True)
    def rerun_topic_by_id(
        self,
        post_id: str,
        post_kickoff_comment: bool = True,
        post_final_comment: bool = True,
    ) -> Dict[str, Any]:
        """Run a topic again, also one already processed (the caller decides that); can skip the public writes."""
        self.link_scope_session(post_id)
        self.declare_topology()
        topic = self.fetch_topic(post_id)
        run_count = int(self.state.get_topic(post_id).get("run_count", 0)) + 1
        self.state.mark_topic(post_id, status="rerun_picked", rerun=True, run_count=run_count, topic=topic)
        return self._run_topic(post_id, topic, rerun=True, kickoff=post_kickoff_comment, publish=post_final_comment)

    @traced("task", "moltbook_fetch_topic")
    def fetch_topic(self, post_id: str) -> Dict[str, Any]:
        """Read the post the run is about, with its full text, in its own SCOPE group."""
        return self.with_full_text(self.get_topic_by_id(post_id))

    @traced("task", "summarize", redact=("consensus_payload",))
    def summarize_phase(self, consensus_payload: Dict[str, Any]) -> Dict[str, Any]:
        """The summariser's call (`consensus_summarizer.tool`), in its own SCOPE group. The payload is not recorded
        here again: the summariser's own span records it."""
        return summarize_for_moltbook(consensus_payload=consensus_payload, api_key=self.cfg.litellm_api_key,
                                      model=self.cfg.litellm_model, timeout=300)

    @traced("task", "moltbook_publish", redact=("consensus_payload", "summary"))
    def publish_summarized_result(self, post_id: str, consensus_payload: Dict[str, Any],
                                  summary: Dict[str, Any]) -> Dict[str, Any]:
        """Post the summary on the topic, then each agent's comment as a reply to it from the agent's own account."""
        parent_comment_id: Optional[str] = None
        # What actually reached Moltbook (network or verification errors are caught below).
        published: Dict[str, Any] = {"root": False, "replies": [], "failed_replies": []}
        consensus_text = summary.get("consensus_outcome", "").strip()
        agent_comments = summary.get("agent_comments", [])

        print("\n" + "="*70)
        print("🏆 FINAL NEGOTIATION CONSENSUS REACHED 🏆")
        print("="*70)
        print(f"\n{consensus_text}\n")
        print("-" * 70)
        print("INDIVIDUAL AGENT PERSPECTIVES:")
        for item in agent_comments:
            print(f"\n>> {item.get('agent').upper()}:")
            print(item.get('comment'))
        print("="*70 + "\n")

        root_comment_content = f"### Negotiation Consensus Summary\n\n{consensus_text}"

        try:
            print("Attempting to publish primary root consensus node to Moltbook...")
            root_response = self.moltbook.comment_on_post(post_id=post_id, content=root_comment_content)
            parent_comment_id = root_response.get("comment", {}).get("id")
            if not parent_comment_id:
                print("CRITICAL: Root comment node returned no valid ID. Defaulting to flat fallback layout.")
                summary["published"] = published
                return summary

            print(f"Root comment created (ID: {parent_comment_id}). Waiting until it shows on the post...")
            published["root"] = self.moltbook.went_public(post_id, root_response, wait_seconds=12)

        except Exception as e:
            # Keep going even if the root comment's verification challenge fails.
            print(f"\n[DEMO WARNING] Moltbook Root comment posting failed (Verification/CAPTCHA error): {e}")
            print("The consensus was successfully generated and printed above.")
            published["failed_replies"] = [item.get("agent", "") for item in agent_comments]
            summary["published"] = published
            return summary      # without the root comment, the replies would stand alone on the post

        # Each agent replies under the root comment.
        sent = []
        for item in reversed(agent_comments):
            raw_handle = item.get("agent", "").lower().strip().replace("_agent", "")
            comment_body = item.get("comment", "").strip()

            if not raw_handle or not comment_body:
                continue

            own_key = os.getenv(f"MOLTBOOK_API_KEY_{raw_handle.upper()}")      # each agent replies from its own account
            identity_client = (MoltbookClient(own_key, self.cfg.moltbook_base_url, self.moltbook.verify_ssl,
                                              account=raw_handle, state=self.state)
                               if own_key else self.moltbook)

            try:
                print(f"Publishing child node perspective for agent identity: [{raw_handle}]...")
                response = identity_client.comment_on_post(post_id=post_id, content=comment_body, parent_id=parent_comment_id)
                sent.append((raw_handle, response))
                time.sleep(6.0)
            except Exception as e:
                published["failed_replies"].append(raw_handle)
                print(f"Failed to post independent identity reply for {raw_handle}: {e}")

        for raw_handle, response in sent:
            public = self.moltbook.went_public(post_id, response)
            published["replies" if public else "failed_replies"].append(raw_handle)

        summary["published"] = published
        if not publish_complete(summary):
            print(f"PUBLISH INCOMPLETE: summary posted={published['root']}, "
                  f"replies posted={published['replies']}, failed={published['failed_replies']}. "
                  f"Look at the post first: a re-run (process {post_id} --force) posts everything again.")
        return summary


def make_config_from_env() -> BridgeConfig:
    defaults = BridgeConfig()

    def items(name: str, sep: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
        return tuple(t.strip() for t in os.getenv(name, "").split(sep) if t.strip()) or default

    return BridgeConfig(
        moltbook_base_url=os.getenv("MOLTBOOK_BASE_URL", defaults.moltbook_base_url),
        moltbook_api_key=os.getenv("MOLTBOOK_API_KEY", ""),
        submolt_name=os.getenv("MOLTBOOK_SUBMOLT", defaults.submolt_name),
        submolt_display_name=os.getenv("MOLTBOOK_SUBMOLT_DISPLAY", defaults.submolt_display_name),
        submolt_description=os.getenv("MOLTBOOK_SUBMOLT_DESCRIPTION", defaults.submolt_description),
        bus_url=os.getenv("BUS_URL", ""),
        concord_sender_id=os.getenv("CONCORD_SENDER_ID", defaults.concord_sender_id),
        concord_state_path=os.getenv("CONCORD_STATE_PATH", defaults.concord_state_path),
        concord_satisfaction_threshold=os.getenv("CONCORD_THRESHOLD", defaults.concord_satisfaction_threshold),
        concord_budget=int(os.getenv("CONCORD_BUDGET", defaults.concord_budget)),
        concord_timeout_seconds=int(os.getenv("CONCORD_TIMEOUT", defaults.concord_timeout_seconds)),
        accord_enabled=os.getenv("ACCORD_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"),
        accord_state_path=os.getenv("ACCORD_STATE_PATH", defaults.accord_state_path),
        accord_reply_timeout_seconds=int(os.getenv("ACCORD_REPLY_TIMEOUT", defaults.accord_reply_timeout_seconds)),
        accord_key_terms=items("ACCORD_KEY_TERMS", ",", defaults.accord_key_terms),
        accord_required_knowledge=items("ACCORD_REQUIRED_KNOWLEDGE", "|", defaults.accord_required_knowledge),
        accord_objective_clauses=items("ACCORD_OBJECTIVE_CLAUSES", "|", defaults.accord_objective_clauses),
        concord_x_reject=os.getenv("CONCORD_X_REJECT") or defaults.concord_x_reject,
        concord_x_ideal=os.getenv("CONCORD_X_IDEAL") or defaults.concord_x_ideal,
        agent_handles=env_agent_handles() or defaults.agent_handles,
        state_path=os.getenv("BRIDGE_STATE_PATH", defaults.state_path),
        litellm_api_key=os.getenv("LITELLM_API_KEY", ""),
        litellm_model=os.getenv("LITELLM_MODEL", defaults.litellm_model),
        scenario_facts=os.getenv("SCENARIO_FACTS", defaults.scenario_facts),
        initiator_inputs=os.getenv("INITIATOR_INPUTS", defaults.initiator_inputs).strip().lower() or defaults.initiator_inputs,
    )