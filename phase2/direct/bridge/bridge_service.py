from __future__ import annotations
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import requests
import urllib3

import random

from summariser_module import LITELLM_URL, RETRYABLE_STATUS_CODES, env_agent_handles, summarize_for_moltbook
from initiator_inputs import Initiator, litellm_ask
from bus_client import HttpBus
from concord_script_runner import ConcordScriptRunner
from accord_runner import AccordRunner, render_contract, roster_agents
from observability import (DEFAULT_APP_NAME, INITIATOR, annotate, close_goal, current_session_id, goal_text, open_goal,
                           bridge_records_agent_turns, scope_marker, set_post_id, traced)
import turn_text
from protocol_turns import ACCORD, CONCORD, ProtocolTurns

try:
    # solver.py: LLM decoding of Moltbook's obfuscated math challenges + rule-based cross-check.
    from solver import calculate_answer as _ext_calculate_answer
except Exception:
    _ext_calculate_answer = None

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


# Consecutive failed verification challenges after which the bridge stops posting (Moltbook suspends an account at 10).
MAX_VERIFY_FAILURES = 8

# Blended Rates (85% Input / 15% Output ratio) based on official model pricing per token:
# - Gemini 2.5 Flash : ($0.10 * 0.85 + $0.40 * 0.15) / 1,000,000 = $0.000000145 per token
# - GPT-4o-mini      : ($0.15 * 0.85 + $0.60 * 0.15) / 1,000,000 = $0.0000002175 per token
# - Claude 3.5 Sonnet: ($3.00 * 0.85 + $15.00 * 0.15) / 1,000,000 = $0.0000048 per token
MODEL_BLENDED_RATES = {
    "gemini": Decimal("0.000000145"),
    "gpt-4o-mini": Decimal("0.0000002175"),
    "sonnet": Decimal("0.0000048")
}

urllib3.disable_warnings()

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def estimate_tokens_from_spend(spend_usd: Decimal, model_family: str = "gemini") -> int:
    """Reverse-engineers estimated token consumption from a Decimal USD spend delta."""
    if spend_usd <= Decimal("0"):
        return 0
    rate = MODEL_BLENDED_RATES.get(model_family, MODEL_BLENDED_RATES["gemini"])
    return int(spend_usd / rate)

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
    litellm_user_id1: str = ""
    litellm_api_key2: str = ""
    litellm_user_id2: str = ""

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

    @staticmethod
    def _json_default(obj: Any) -> Any:
        # A Decimal (e.g. a LiteLLM spend value) is stored as an exact string; the state file is only a record.
        if isinstance(obj, Decimal):
            return str(obj)
        raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")

    def save(self) -> None:
        """Write to a temporary file beside the state, flush it to disk, then rename it over the state: a crash or a
        Docker shutdown mid-write leaves the old file whole, never an empty or half-written one (an empty state file
        made the watcher treat every recent post as new)."""
        text = json.dumps(self.data, indent=2, sort_keys=True, default=self._json_default)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def has_seen_topic(self, post_id: str) -> bool:
        return str(post_id) in self.data.setdefault("processed_topics", {})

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


class MoltbookClient:
    MAX_RETRIES = 5
    BASE_DELAY = 1
    MAX_DELAY = 60
    RETRYABLE_STATUS_CODES = RETRYABLE_STATUS_CODES
    def __init__(self, api_key: str, base_url: str = "https://www.moltbook.com/api/v1", verify_ssl: bool = False):
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        self.consecutive_verify_failures = 0

    def _request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None, json_body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        for attempt in range(self.MAX_RETRIES):
            res = requests.request(
                method,
                url,
                headers=self.headers,
                params=params or {},
                json=json_body,
                verify=self.verify_ssl,
                timeout=30,
            )
            print(f"MOLTBOOK {method} {path} (Attempt {attempt+1}) - Status: {res.status_code}")

            if res.status_code < 400:
                return res.json()

            if res.status_code not in self.RETRYABLE_STATUS_CODES:
                raise RuntimeError(f"Moltbook {method} failed {res.status_code}: {res.text}")

            if attempt < self.MAX_RETRIES - 1:
                temp = min(self.MAX_DELAY, self.BASE_DELAY * (2 ** attempt))  # exp backoff
                delay = (temp / 2) + random.uniform(0, temp / 2)             # equal jitter
                print(f"Moltbook {method} rate limited/unavailable "
                      f"[Attempt {attempt+1}] Status {res.status_code}. Retrying in {delay:.2f}s...")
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
        return self._request("POST", path, json_body=payload)

    def create_submolt(self, name: str, display_name: str, description: str) -> Dict[str, Any]:
        payload = {
            "name": name,
            "display_name": display_name,
            "description": description,
        }
        return self._post("/submolts", payload)

    def get_submolt(self, name: str) -> Dict[str, Any]:
        return self._get(f"/submolts/{name}")

    def ensure_submolt(self, name: str, display_name: str, description: str) -> Dict[str, Any]:
        try:
            data = self.get_submolt(name)
            print(f"SubMolt exists: {name}")
            return data
        except Exception as get_exc:
            print(f"SubMolt lookup failed, trying create: {get_exc}")
            try:
                data = self.create_submolt(name, display_name, description)
                print(f"SubMolt created: {name}")
                return data
            except Exception as create_exc:
                # If create races with an existing SubMolt, one final get is useful.
                print(f"SubMolt create failed, retrying get: {create_exc}")
                return self.get_submolt(name)

    def solve_challenge_legacy(self, text: str) -> float:
        # Strip punctuation so Moltbook's random noise symbols (/, -, *, +) don't trigger the wrong operation.
        clean_text = re.sub(r'[^a-zA-Z0-9\s]', ' ', text).lower()
        
        number_map = {
            "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
            "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
            "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
            "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
            "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
            "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
        }

        def extract_nums(raw_text):
            found = []
            for m in re.finditer(r'\d+', raw_text):
                found.append((m.start(), int(m.group())))

            temp = raw_text
            for word, val in sorted(number_map.items(), key=lambda x: len(x[0]), reverse=True):
                pattern = r'\b' + r'\s*'.join(re.escape(c) for c in word) + r'\b'
                for m in re.finditer(pattern, temp):
                    found.append((m.start(), val))
                    temp = temp[:m.start()] + " " * (m.end() - m.start()) + temp[m.end():]

            # Sort and merge tens+units (e.g., 20, 3 -> 23)
            sorted_found = [v for _, v in sorted(found)]
            merged = []
            i = 0
            while i < len(sorted_found):
                curr = sorted_found[i]
                if curr in [20, 30, 40, 50, 60, 70, 80, 90] and i + 1 < len(sorted_found):
                    next_val = sorted_found[i + 1]
                    if 1 <= next_val <= 9:
                        merged.append(curr + next_val)
                        i += 2
                        continue
                merged.append(curr)
                i += 1
            return merged

        nums = extract_nums(clean_text)
        if not nums:
            return 0.0

        # 2. Operator Detection (Words ONLY, no symbols)
        words = clean_text.split()
        if any(k in words for k in ['divide', 'divided', 'over', 'half', 'split']):
            return float(nums[0] / nums[1]) if len(nums) >= 2 and nums[1] != 0 else float(nums[0])
        elif any(k in words for k in ['times', 'multiply', 'multiplied', 'product', 'claws', 'each']):
            return float(nums[0] * nums[1]) if len(nums) >= 2 else float(nums[0])
        elif any(k in words for k in ['minus', 'reduces', 'decreases', 'subtracted', 'subtract', 'lost', 'loses']):
            return float(nums[0] - nums[1]) if len(nums) >= 2 else float(nums[0])
        else:
            # Default to Addition (plus, gains, total, added, combined, etc.)
            return float(sum(nums))

    def verify_content(self, verification: Dict[str, Any]) -> Dict[str, Any]:
        # CIRCUIT BREAKER: halt before Moltbook's 10-failure suspension limit
        if self.consecutive_verify_failures >= MAX_VERIFY_FAILURES:
            raise RuntimeError(
                f"CIRCUIT BREAKER TRIGGERED: {MAX_VERIFY_FAILURES} consecutive verification failures detected. "
                "Halting operations to prevent automatic Moltbook account suspension."
            )

        challenge_text = verification.get("challenge_text", "")
        v_code = verification.get("verification_code")
        
        final_answer = None

        # ATTEMPT 1: Local execution of 3rd-party solver
        if _ext_calculate_answer is not None:
            try:
                ans = _ext_calculate_answer(challenge_text)
                if ans is not None:
                    final_answer = float(ans)
                    print(f"\n[MATH VERIFIER] Primary Solver calculated: {final_answer:.2f}")
            except Exception as e:
                print(f"\n[MATH VERIFIER] Primary solver crashed locally ({e}). Initiating local fallback...")

        # ATTEMPT 2: Local fallback to Legacy Matrix Solver if primary failed
        if final_answer is None:
            final_answer = self.solve_challenge_legacy(challenge_text)
            print(f"\n[MATH VERIFIER] Legacy Solver calculated: {final_answer:.2f}")

        # ONE-SHOT API SUBMISSION
        try:
            response = self._post("/verify", {
                "verification_code": v_code,
                "answer": f"{final_answer:.2f}",
            })
            # Reset the consecutive failure counter on a successful 200 OK
            self.consecutive_verify_failures = 0
            _log_verification(challenge_text, final_answer, "verified")
            return response
            
        except Exception as e:
            _log_verification(challenge_text, final_answer, f"failed: {str(e)[:200]}")
            # If Moltbook returns 400 Incorrect Answer, track the failure
            if "400" in str(e) or "Incorrect answer" in str(e):
                self.consecutive_verify_failures += 1
                print(f"   [!] Verification failed. Consecutive rolling failures: {self.consecutive_verify_failures}/{MAX_VERIFY_FAILURES}")
            raise e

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
        payload = {"content": content}
        if parent_id:
            payload["parent_id"] = str(parent_id)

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
                print(f"WARN: Comment pending but verification failed natively: {e}")
        elif status == "pending":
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

    @traced("tool", "moltbook_kickoff")
    def post_kickoff(self, post_id: str, content: str, attempts: int = 2, wait_seconds: int = 6,
                      poll_seconds: int = 6, max_wait_seconds: int = 60) -> Dict[str, Any]:
        """Post the 'negotiation started' comment, then read it back. Moltbook sometimes accepts and
        verifies it yet it never appears, so if it is not visible the comment is posted once more.
        Never raises: a missing kickoff must not stop the negotiation."""
        data: Dict[str, Any] = {}
        for attempt in range(1, attempts + 1):
            try:
                body = content if attempt == 1 else content + "\n\n(Posted again: the first copy did not appear.)"
                data = self.comment_on_post(post_id, body)
                cid = self.comment_id(data)
                if not cid:
                    print(f"[KICKOFF] attempt {attempt}: no comment id in the response (keys: {sorted(data)}); cannot check it")
                    return data
                # Moltbook shows a new comment only after a delay, so poll before deciding it is missing.
                waited = 0
                while True:
                    time.sleep(wait_seconds if waited == 0 else poll_seconds)
                    waited += wait_seconds if waited == 0 else poll_seconds
                    if self.comment_is_visible(post_id, cid):
                        print(f"[KICKOFF] attempt {attempt}: comment {cid} is visible on the post (after ~{waited}s)")
                        return data
                    if waited >= max_wait_seconds:
                        break
                print(f"[KICKOFF] attempt {attempt}: comment {cid} was accepted but is NOT visible on the post"
                      + (" - posting it again" if attempt < attempts else " - giving up"))
            except Exception as exc:
                print(f"[KICKOFF] attempt {attempt} failed: {exc}")
        return data

FORBIDDEN_PUBLIC_PATTERNS = [
    r"<concord-[a-z-]+[^>]*>",
    r"</concord-[a-z-]+>",
    r"\brun_id=\"[0-9a-f-]{36}\"",
    r"authorization[:=]\s*bearer\s+\S+",
    r"moltbook_sk_[A-Za-z0-9_\-]+",
    r"api[_\- ]?key\s*[:=]",
    r"traceback \(most recent call last\)",
]


def sanitize_public_text(text: str, max_chars: int = 2500) -> str:
    clean = text.strip()
    for pattern in FORBIDDEN_PUBLIC_PATTERNS:
        clean = re.sub(pattern, "[internal detail omitted]", clean, flags=re.I)
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    if len(clean) > max_chars:
        clean = clean[:max_chars - 20].rstrip() + "\n...[truncated]"
    return clean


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
    """True only if the consensus summary and every agent reply were posted to Moltbook."""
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
        if not isinstance(cfg, BridgeConfig):
            raise TypeError("cfg must be BridgeConfig; check for a trailing comma in make_config_from_env()")
        if not cfg.moltbook_api_key:
            raise ValueError("MOLTBOOK_API_KEY is required")
        if not cfg.bus_url:
            raise ValueError("BUS_URL is required")
        self.cfg = cfg
        self.state = BridgeState(cfg.state_path)
        self.moltbook = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url)
        self.concord = build_concord_runner(cfg, HttpBus(cfg.bus_url))
        self.accord = (AccordRunner(HttpBus(cfg.bus_url), cfg.agent_handles, state_path=cfg.accord_state_path,
                                    me=cfg.concord_sender_id, reply_timeout=cfg.accord_reply_timeout_seconds,
                                    overall_timeout=cfg.negotiation_timeout_seconds)
                       if cfg.accord_enabled else None)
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
        self.ensure_submolt()
        posts = self.moltbook.list_submolt_posts(self.cfg.submolt_name, limit=limit)
        return [p for p in posts if p.get("id") and not self.state.has_seen_topic(str(p["id"]))]

    def with_full_text(self, topic: Dict[str, Any]) -> Dict[str, Any]:
        """`topic` with the post's full text. The submolt feed cuts `content` to 500 characters, which dropped the
        asker's own goals from longer posts; on any failure the feed's copy is used and the cut is reported."""
        get_post = getattr(self.moltbook, "get_post", None)
        if get_post is None or not topic.get("id"):
            return topic
        try:
            full = get_post(str(topic["id"]))
        except Exception as exc:  # the run still goes ahead on the feed's text
            print(f"WARN: could not fetch the full post {topic['id']} ({exc}); using the feed's copy "
                  f"({len(topic.get('content') or '')} characters)")
            return topic
        content = full.get("content") if isinstance(full, dict) else None
        if isinstance(content, str) and len(content) > len(topic.get("content") or ""):
            return dict(topic, content=content)
        return topic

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
            if accord_info["status"] != "locked":
                return {"topic": topic, "protocol": "ACCORD", "status": "accord_failed_no_public_summary",
                        "plan": None, "messages": [], "expected_agents": list(cfg.agent_handles),
                        "session": {"state": "ACCORD_FAILED", "reason": accord_info.get("error")}, "context": context,
                        "initiator_inputs": initiator.choices}
            context += "\n\nIntent agreed by the agents before negotiating (ACCORD):\n" + render_contract(accord_info["contract"])
        # ConcordScriptRunner's params are "tau" (the 0.2 script's --satisfaction-threshold flag) and
        # "reply_timeout" (seconds of bus silence before mark-missing; the 0.2 script has no retry knob).
        contract = accord_info["contract"] if accord_info else None
        x_reject, x_ideal = initiator.anchors(contract)
        participants = roster_agents(contract, cfg.agent_handles)   # the paper: the locked roster says who takes part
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
        self.state.mark_topic(post_id, status="picked", topic=topic)
        baseline_snapshot = self.get_proxy_snapshot()             # the token audit reports the use since this point
        def on_started(run_id: str) -> None:
            session = {"coordination_session_id": run_id}
            self.state.mark_topic(post_id, status="negotiating", concord_run=session)
            self.moltbook.post_kickoff(post_id, kickoff_comment(session))
            self.state.mark_topic(post_id, status="kickoff_posted")

        payload = self.negotiate(topic, on_started=on_started)
        if payload.get("status") != "session_complete":
            self.state.mark_topic(
                post_id,
                status=payload.get("status"),
                final_summary=None,
                session_result=payload,
            )
            print("Session did not complete; no final Moltbook summary will be published.")
            return self.state.get_topic(post_id)

        summary = self.publish_summarized_result(post_id, payload, baseline_snapshot, self.summarize_phase(payload))
        self.state.mark_topic(
            post_id,
            status="final_posted" if publish_complete(summary) else "publish_incomplete",
            final_summary=summary,
            session_result=payload,
        )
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
        # roster keeps the old rule: only posts in its own submolt, found through the feed.
        if env_agent_handles():
            try:
                post = self.moltbook.get_post(post_id)
            except RuntimeError:
                post = {}
            if str(post.get("id")) == str(post_id):
                return post
        self.ensure_submolt()
        posts = self.moltbook.list_submolt_posts(self.cfg.submolt_name, limit=limit)
        for topic in posts:
            if str(topic.get("id")) == str(post_id):
                return topic
        raise ValueError(f"No topic found with id: {post_id}")

    def fetch_proxy_usage(self, api_key: str, user_id: str) -> Dict[str, Any]:
        """Cumulative spend and token usage from the LiteLLM proxy's /user/info, with Decimal precision."""
        if not api_key or not user_id:
            return {"total_tokens": 0, "spend": Decimal("0.0")}
        
        # LITELLM_URL may be the base URL, .../v1 or .../v1/chat/completions; /user/info lives at the root.
        base_litellm_url = os.getenv("LITELLM_URL", "https://litellm.prod.outshift.ai").strip().rstrip("/")
        for suffix in ("/chat/completions", "/v1"):
            if base_litellm_url.endswith(suffix):
                base_litellm_url = base_litellm_url[: -len(suffix)]
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        try:
            url = f"{base_litellm_url}/user/info?user_id={user_id}"
            response = requests.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json().get("user_info", {})
                spend_val = data.get("spend", 0.0)
                return {
                    "total_tokens": data.get("total_tokens", 0),
                    "spend": Decimal(str(spend_val))
                }
            else:
                print(f"Proxy query returned HTTP {response.status_code}: {response.text[:200]}")
        except Exception as e:
            print(f"Proxy query network error: {e}")
            
        return {"total_tokens": 0, "spend": Decimal("0.0")}

    def get_proxy_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Cumulative spend and tokens of the two LiteLLM users: key 1 (bridge and summariser) and key 2 (the Hermes agents)."""
        return {
            "key1_cluster": self.fetch_proxy_usage(self.cfg.litellm_api_key, user_id=self.cfg.litellm_user_id1),
            "hermes_cluster": self.fetch_proxy_usage(self.cfg.litellm_api_key2, user_id=self.cfg.litellm_user_id2),
        }

    @staticmethod
    def _usage_delta(final: Dict[str, Dict[str, Any]], base: Dict[str, Dict[str, Any]], key: str,
                     model_family: str) -> Tuple[Decimal, int]:
        """(cost, tokens) spent under `key` between two snapshots; tokens estimated from the cost when the proxy has none."""
        now, before = final.get(key, {}), base.get(key, {})
        cost = now.get("spend", Decimal("0")) - before.get("spend", Decimal("0"))
        tokens = now.get("total_tokens", 0) - before.get("total_tokens", 0)
        if tokens <= 0 and cost > Decimal("0"):
            tokens = estimate_tokens_from_spend(cost, model_family=model_family)
        return cost, tokens

    def print_token_audit(self, baseline_snapshot: Dict[str, Dict[str, Any]]):
        """Print the spend and tokens used since `baseline_snapshot`, with the agents' share split equally."""
        final_snapshot = self.get_proxy_snapshot()
        key1_cost, key1_tokens = self._usage_delta(final_snapshot, baseline_snapshot, "key1_cluster", "sonnet")
        hermes_cost, hermes_tokens = self._usage_delta(final_snapshot, baseline_snapshot, "hermes_cluster", "gemini")
        grand_total_tokens = key1_tokens + hermes_tokens
        grand_total_cost = key1_cost + hermes_cost

        agent_handles = self.cfg.agent_handles
        num_agents = len(agent_handles)
        per_agent_cost = hermes_cost / Decimal(num_agents) if hermes_cost > Decimal("0") else Decimal("0")
        per_agent_tokens = hermes_tokens // num_agents if hermes_tokens > 0 else 0

        print("\n" + "="*80)
        print(" 📊 SESSION RUN TOKEN & COST BREAKDOWN (DELTA TRACKING)")
        print("="*80)
        print(f" [User Key 1] Agents & Summariser : ~{key1_tokens:,} tokens | ${key1_cost:.8f}")
        print("-" * 80)
        print(f" [User Key 2] 4 Hermes Agents (gemini)  : ~{hermes_tokens:,} tokens | ${hermes_cost:.8f}")
        
        for agent in agent_handles:
            print(f"   ├─ {agent:<20}                  : ~{per_agent_tokens:,} tokens | ${per_agent_cost:.8f}")
            
        print("="*80)
        print(f" GRAND TOTAL FOR THIS ORCHESTRATION LOOP")
        print(f" TOKENS CONSUMED: ~{grand_total_tokens:,}  |  TOTAL COST: ${grand_total_cost:.8f}")
        print("="*80 + "\n")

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
        existing = self.state.get_topic(post_id)
        run_count = int(existing.get("run_count", 0)) + 1
        baseline_snapshot = self.get_proxy_snapshot()
        self.state.mark_topic(
            post_id,
            status="rerun_picked",
            rerun=True,
            run_count=run_count,
            topic=topic,
        )
        def on_started(run_id: str) -> None:
            session = {"coordination_session_id": run_id}
            self.state.mark_topic(
                post_id, status="rerun_negotiating", concord_run=session,
                last_rerun_at=utc_now(), run_count=run_count)
            if post_kickoff_comment:
                self.moltbook.post_kickoff(post_id, kickoff_comment(session, rerun=True))
                self.state.mark_topic(post_id, status="rerun_kickoff_posted", run_count=run_count)

        payload = self.negotiate(topic, on_started=on_started)
        if payload.get("status") != "session_complete":
            self.state.mark_topic(
                post_id,
                status=payload.get("status"),
                final_summary=None,
                session_result=payload,
                run_count=run_count,
            )
            print("Session did not complete; no final Moltbook summary was published.")
            return self.state.get_topic(post_id)

        summary = self.summarize_phase(payload)
        if post_final_comment:
            summary = self.publish_summarized_result(post_id, payload, baseline_snapshot, summary)
            final_status = "rerun_final_posted" if publish_complete(summary) else "rerun_publish_incomplete"
        else:
            final_status = "rerun_complete_not_published"

        self.state.mark_topic(
            post_id,
            status=final_status,
            final_summary=summary,
            session_result=payload,
            run_count=run_count,
        )
        return self.state.get_topic(post_id)

    @traced("task", "moltbook_fetch_topic")
    def fetch_topic(self, post_id: str) -> Dict[str, Any]:
        """Read the post the run is about, with its full text, in its own SCOPE group."""
        return self.with_full_text(self.get_topic_by_id(post_id))

    @traced("task", "summarize", redact=("consensus_payload",))
    def summarize_phase(self, consensus_payload: Dict[str, Any]) -> Dict[str, Any]:
        """The summariser's call (`consensus_summarizer.tool`), in its own SCOPE group. The payload is not recorded
        here again: the summariser's own span records it."""
        return self.summarize_consensus_for_moltbook(consensus_payload)

    def summarize_consensus_for_moltbook(self, consensus_payload):
      return summarize_for_moltbook(
          consensus_payload=consensus_payload,
          api_key=self.cfg.litellm_api_key,
          model=self.cfg.litellm_model,
          timeout=300,
      )

    @traced("task", "moltbook_publish", redact=("consensus_payload", "summary"))
    def publish_summarized_result(self, post_id: str, consensus_payload: Dict[str, Any],
                                  baseline_snapshot: Dict[str, Dict[str, Any]],
                                  summary: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Posts the agent outputs as nested sub-replies, then prints the token use since `baseline_snapshot`."""
        parent_comment_id: Optional[str] = None
        # What actually reached Moltbook (network or verification errors are caught below).
        published: Dict[str, Any] = {"root": False, "replies": [], "failed_replies": []}
        if summary is None:
            summary = self.summarize_consensus_for_moltbook(consensus_payload)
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
            published["root"] = bool(parent_comment_id)
            if not parent_comment_id:
                print("CRITICAL: Root comment node returned no valid ID. Defaulting to flat fallback layout.")
                summary["published"] = published
                return summary

            print(f"Root comment created (ID: {parent_comment_id}). Waiting 12s for Moltbook search index to propagate...")
            time.sleep(12.0)

        except Exception as e:
            # Keep going even if the root comment's verification challenge fails.
            print(f"\n[DEMO WARNING] Moltbook Root comment posting failed (Verification/CAPTCHA error): {e}")
            print("The consensus was successfully generated and printed above.")

        # Post agent sub-replies even if the root comment posting had an issue.
        agent_token_map = {
            "financeguard": os.getenv("MOLTBOOK_API_KEY_FINANCEGUARD"),
            "careermax": os.getenv("MOLTBOOK_API_KEY_CAREERMAX"),
            "studentlife": os.getenv("MOLTBOOK_API_KEY_STUDENTLIFE"),
            "riskanalyst": os.getenv("MOLTBOOK_API_KEY_RISKANALYST")
        }

        for item in reversed(agent_comments):
            raw_handle = item.get("agent", "").lower().strip().replace("_agent", "")
            comment_body = item.get("comment", "").strip()

            if not raw_handle or not comment_body:
                continue

            specific_token = agent_token_map.get(raw_handle)
            if specific_token:
                identity_client = MoltbookClient(
                    api_key=specific_token,
                    base_url=self.cfg.moltbook_base_url,
                    verify_ssl=self.moltbook.verify_ssl
                )
            else:
                identity_client = self.moltbook

            try:
                print(f"Publishing child node perspective for agent identity: [{raw_handle}]...")
                identity_client.comment_on_post(
                    post_id=post_id,
                    content=comment_body,
                    parent_id=parent_comment_id
                )
                published["replies"].append(raw_handle)
                time.sleep(6.0)
            except Exception as e:
                published["failed_replies"].append(raw_handle)
                print(f"Failed to post independent identity reply for {raw_handle}: {e}")

        # Trigger token and cost audit right before returning
        self.print_token_audit(baseline_snapshot=baseline_snapshot)

        summary["published"] = published
        if not publish_complete(summary):
            print(f"PUBLISH INCOMPLETE: summary posted={published['root']}, "
                  f"replies posted={published['replies']}, failed={published['failed_replies']}. "
                  f"Re-run with: process {post_id} --force")
        return summary


def make_config_from_env() -> BridgeConfig:
    defaults = BridgeConfig()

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
        accord_key_terms=tuple(t.strip() for t in os.getenv("ACCORD_KEY_TERMS", "").split(",") if t.strip()) or defaults.accord_key_terms,
        accord_required_knowledge=tuple(t.strip() for t in os.getenv("ACCORD_REQUIRED_KNOWLEDGE", "").split("|") if t.strip())
        or defaults.accord_required_knowledge,
        accord_objective_clauses=tuple(t.strip() for t in os.getenv("ACCORD_OBJECTIVE_CLAUSES", "").split("|") if t.strip())
        or defaults.accord_objective_clauses,
        concord_x_reject=os.getenv("CONCORD_X_REJECT") or defaults.concord_x_reject,
        concord_x_ideal=os.getenv("CONCORD_X_IDEAL") or defaults.concord_x_ideal,
        agent_handles=env_agent_handles() or defaults.agent_handles,
        state_path=os.getenv("BRIDGE_STATE_PATH", defaults.state_path),
        litellm_api_key=os.getenv("LITELLM_API_KEY", ""),
        litellm_user_id1=os.getenv("LITELLM_USER_ID1", ""),
        litellm_api_key2=os.getenv("LITELLM_API_KEY2", ""),
        litellm_user_id2=os.getenv("LITELLM_USER_ID2", ""),         
        litellm_model=os.getenv("LITELLM_MODEL", defaults.litellm_model),
        scenario_facts=os.getenv("SCENARIO_FACTS", defaults.scenario_facts),
        initiator_inputs=os.getenv("INITIATOR_INPUTS", defaults.initiator_inputs).strip().lower() or defaults.initiator_inputs,
    )