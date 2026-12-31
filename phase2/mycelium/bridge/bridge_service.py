from __future__ import annotations
import json
import os
import re
import secrets
import string
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import requests

import random
from http import HTTPStatus

from summariser_module import summarize_for_moltbook
from observability import (annotate, is_enabled as tracing_enabled, record_room_trajectory, scope_marker,
                           set_post_id, traced)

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


# Failed verification challenges in a row after which an account stops posting (Moltbook suspends it at 10).
MAX_VERIFY_FAILURES = 8

RETRYABLE_STATUS_CODES = {
HTTPStatus.TOO_MANY_REQUESTS,      # 429
HTTPStatus.REQUEST_TIMEOUT,        # 408
HTTPStatus.INTERNAL_SERVER_ERROR,  # 500
HTTPStatus.BAD_GATEWAY,            # 502
HTTPStatus.SERVICE_UNAVAILABLE,    # 503
HTTPStatus.GATEWAY_TIMEOUT         # 504
}

# Blended Rates (85% Input / 15% Output ratio) based on official model pricing per token:
# - Gemini 2.5 Flash : ($0.10 * 0.85 + $0.40 * 0.15) / 1,000,000 = $0.000000145 per token
# - GPT-4o-mini      : ($0.15 * 0.85 + $0.60 * 0.15) / 1,000,000 = $0.0000002175 per token
# - Claude 3.5 Sonnet: ($3.00 * 0.85 + $15.00 * 0.15) / 1,000,000 = $0.0000048 per token
MODEL_BLENDED_RATES = {
    "gemini": Decimal("0.000000145"),
    "gpt-4o-mini": Decimal("0.0000002175"),
    "sonnet": Decimal("0.0000048")
}


def env_agent_handles() -> Tuple[str, ...]:
    """AGENT_HANDLES (comma-separated) from the environment: a simulated roster. Empty when unset. While it is set,
    every Moltbook write is refused (MoltbookClient._post), as in the direct stack."""
    return tuple(h.strip().lower() for h in os.getenv("AGENT_HANDLES", "").split(",") if h.strip())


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

    mycelium_base_url: str = ""
    mycelium_room: str = "moltbook-mycelium-demo"
    mycelium_sender_handle: str = "moltbook-bridge"

    state_path: str = "bridge_state.json"
    poll_interval_seconds: int = 5
    negotiation_timeout_seconds: int = 1500
    # Run an `accord` (members agree on what the question means) before the `concord`.
    accord_enabled: bool = True
    accord_timeout_seconds: int = 300
    # Fixes the concord may send for after the first pick. Each fix is 2 turns (propose + re-rate)
    # on top of the 3 opening turns (anchor, propose, rate): 2 fixes = at most 7 turns.
    concord_fixes: int = 2
    midpoint_after_seconds: int = 9999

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
        # session_result carries baseline_snapshot, whose LiteLLM spend values are Decimal
        # (get_proxy_snapshot). Store them as exact strings; the state file is only a record.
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

    def needs_run(self, post_id: str) -> bool:
        """True for a new topic, and once more for one whose first run was cut short by an error or a restart. A run
        cut short while publishing is not repeated: its comments may already be public."""
        entry = self.get_topic(post_id)
        return not self.has_seen_topic(post_id) or (
            entry.get("attempts") == 1
            and entry.get("status") in ("picked", "triggered_mycelium", "kickoff_posted", "negotiated"))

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


class MoltbookClient:
    MAX_RETRIES = 5
    BASE_DELAY = 1
    MAX_DELAY = 60
    RETRYABLE_STATUS_CODES = RETRYABLE_STATUS_CODES
    def __init__(self, api_key: str, base_url: str = "https://www.moltbook.com/api/v1", verify_ssl: bool = True,
                 account: str = "bridge", state: Optional[BridgeState] = None):
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        self.account, self.state = account, state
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
        import re
        
        # 1. Strip ALL punctuation. Only keep letters, numbers, and spaces.
        # This prevents Moltbook's random noise symbols (/, -, *, +) from triggering the wrong math operation.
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
            self._record_verification(True)
            _log_verification(challenge_text, final_answer, "verified")
            return response
            
        except Exception as e:
            _log_verification(challenge_text, final_answer, f"failed: {str(e)[:200]}")
            self._record_verification(False)
            raise e

    @traced("tool", "moltbook_list_posts")
    def list_submolt_posts(self, submolt_name: str, limit: int = 20) -> List[Dict[str, Any]]:
        data = self._get(f"/submolts/{submolt_name}/feed?sort=new&limit={limit}")
        return data.get("posts", [])

    @traced("tool", "moltbook_get_post")
    def get_post(self, post_id: str) -> Dict[str, Any]:
        """One post by id, from any submolt (GET /posts/{id})."""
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
                waited = self.wait_until_visible(post_id, cid, wait_seconds, poll_seconds, max_wait_seconds)
                if waited:
                    print(f"[KICKOFF] attempt {attempt}: comment {cid} is visible on the post (after ~{waited}s)")
                    return data
                print(f"[KICKOFF] attempt {attempt}: comment {cid} was accepted but is NOT visible on the post"
                      + (" - posting it again" if attempt < attempts else " - giving up"))
            except Exception as exc:
                print(f"[KICKOFF] attempt {attempt} failed: {exc}")
        return data

class MyceliumClient:
    """Drives Mycelium 3.0.83 by shelling out to the official `mycelium` CLI (the same binary
    baked into bridge/Dockerfile and agents/Dockerfile) — one thing to track the backend's wire
    protocol, instead of this file hand-rolling HTTP calls against endpoints that change every
    release. The CLI reads MYCELIUM_API_URL from the environment directly (no config.toml needed).
    """

    def __init__(self, base_url: str, handle: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.handle = handle
        self._env = {**os.environ, "MYCELIUM_API_URL": self.base_url}

    def _run(self, *args: str, timeout: float = 30.0, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["mycelium", *args]
        print("MYCELIUM:", " ".join(cmd))
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self._env)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip()
            print(f"MYCELIUM ERROR ({res.returncode}): {msg[:1000]}")
            if check:
                raise RuntimeError(f"mycelium {args[0]} failed ({res.returncode}): {msg}")
        return res

    def _json(self, *args: str, timeout: float = 30.0, check: bool = True) -> Optional[Dict[str, Any]]:
        res = self._run(*args, "--json", timeout=timeout, check=check)
        if res.returncode != 0:
            return None
        try:
            return json.loads(res.stdout) if res.stdout.strip() else {}
        except json.JSONDecodeError:
            print(f"MYCELIUM WARN: non-JSON output from `mycelium {args[0]}`: {res.stdout[:300]!r}")
            return None

    SCOPE_KEY = "scope/{slug}"

    def set_scope_marker(self, room_name: str, row_id: str, marker: str) -> bool:
        """Save the SCOPE session marker for this task in room memory (`scope/<slug>`). The agents' `mycelium`
        adapter reads it on every wake for the task and appends it to the prompt, so their spans join the bridge's
        SCOPE session whatever the conductor's wake text quotes. No-op without a marker (tracing off)."""
        if not marker or not row_id:
            return False
        key = self.SCOPE_KEY.format(slug=self.memory_slug(row_id))
        res = self._run("memory", "set", key, marker, "--room", room_name, "--handle", self.handle, check=False)
        return res.returncode == 0

    def room_send(self, room_name: str, content: str) -> None:
        """Post a broadcast message to the room (not inside any task's thread)."""
        self._run("room", "send", content, "--room", room_name, "--handle", self.handle, check=False)

    @traced("tool", "mycelium_new_task")
    def new_task(self, room_name: str, title: str, body: str) -> Optional[str]:
        """Create a board task; returns its row id/key (e.g. 'work/should-nyu-or-asu'), or None."""
        data = self._json("board", "new", title, body, "--room", room_name, "--handle", self.handle)
        if not data:
            return None
        return data.get("key") or data.get("id")

    @traced("tool", "mycelium_coordinate")
    def coordinate(self, room_name: str, row_id: str, members: Tuple[str, ...], question: str,
                   phase: str = "concord", fixes: Optional[int] = None) -> bool:
        """Open a conductor phase (`concord` or `accord`) on the task so the given members work
        it out inside its thread. `@~handle` names a member without waking them -
        the conductor addresses each one itself as the flow proceeds."""
        mentions = " ".join(f"@~{m}" for m in members)
        # `fixes=N` caps the concord's fix rounds (the conductor reads it from anywhere in the ask).
        opts = f" fixes={fixes}" if fixes is not None and phase == "concord" else ""
        ask = f"{phase} {mentions}{opts}: {question}"
        res = self._run("board", "coordinate", row_id, "conductor", ask, "--room", room_name, "--handle", self.handle, check=False)
        return res.returncode == 0

    @staticmethod
    def memory_slug(row_id: str) -> str:
        """The conductor saves its outputs under the task's slug WITHOUT the board prefix:
        task 'work/foo' -> context/summary/foo and context/decision/foo."""
        return row_id.rsplit("/", 1)[-1]

    def accord_summary(self, room_name: str, row_id: str) -> Optional[Dict[str, Any]]:
        """The conductor's saved shared summary for an `accord` run on this task, or None while
        it is still running (or was never opened)."""
        return self._json("memory", "get", f"context/summary/{self.memory_slug(row_id)}", "--room", room_name, check=False)

    def decision(self, room_name: str, row_id: str) -> Optional[Dict[str, Any]]:
        """The conductor's saved outcome for a `concord` run on this task, or None while it's
        still negotiating (or was never opened)."""
        return self._json("memory", "get", f"context/decision/{self.memory_slug(row_id)}", "--room", room_name, check=False)

    @traced("tool", "mycelium_task_messages")
    def task_messages(self, room_name: str, row_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Every message posted in the task's own thread (its negotiation/discussion),
        oldest first."""
        return self.task_messages_untraced(room_name, row_id, limit)

    def task_messages_untraced(self, room_name: str, row_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        """`task_messages` without its SCOPE tool span: for the bridge's own polling, which would
        otherwise add one span per poll."""
        data = self._json(
            "board", "messages", row_id, "--room", room_name, "--limit", str(limit), check=False
        )
        messages = (data or {}).get("messages") or []
        return list(reversed(messages))  # the CLI prints newest first

FORBIDDEN_PUBLIC_PATTERNS = [
    r"mycelium respond [^\n]+",
    r"mycelium board coordinate [^\n]+",
    r"mycelium room send [^\n]+",
    r"authorization[:=]\s*bearer\s+\S+",
    r"moltbook_sk_[A-Za-z0-9_\-]+",
    r"\bsk-[A-Za-z0-9_\-]{16,}",
    r"api[_\- ]?key\s*[:=]\s*\S+",
    r"traceback \(most recent call last\)",
]


def sanitize_public_text(text: str) -> str:
    clean = text.strip()
    for pattern in FORBIDDEN_PUBLIC_PATTERNS:
        clean = re.sub(pattern, "[internal detail omitted]", clean, flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", clean)


_TAG_RE = re.compile(r"^#[A-Z0-9]{6}\b")


def unique_tag() -> str:
    """A fresh 6-character alphanumeric tag such as '#K7Q2ZP' (36^6, about 2 billion values)."""
    return "#" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))


def with_unique_tag(title: str) -> str:
    """Put a unique '#XXXXXX ' tag in front of a title so no two titles are ever the same.
    A title that already starts with a tag keeps it, so a post and its board task share one."""
    title = title.strip()
    return title if _TAG_RE.match(title) else f"{unique_tag()} {title}"


def build_task_title(topic: Dict[str, Any]) -> str:
    # Tag once per topic so the task title, body and question all show the same tag.
    if "_task_title" not in topic:
        topic["_task_title"] = with_unique_tag(topic.get("title") or topic.get("name") or "Moltbook topic")[:200]
    return topic["_task_title"]  # board task titles are short row labels, not the scenario itself


def build_task_body(topic: Dict[str, Any], cfg: BridgeConfig) -> str:
    """The board task's body: what the four specialists are negotiating. Each agent's own
    lens/role-isolation rules live in its SOUL.md (and the room's SKILL.md covers the CLI), so
    this stays scoped to the scenario itself plus the one framing rule that's specific to this
    demo: there is no outside party to consult, only the options already on the table."""
    title = build_task_title(topic)
    body = topic.get("content") or topic.get("body") or topic.get("text") or ""
    facts = cfg.scenario_facts.strip()
    facts_line = f"\nFixed facts: {facts}\n" if facts else ""
    return f"""{title}

{body}
{facts_line}
Goal: agree on one practical recommendation. There is no outside admissions office, document
or person to consult — the options already described above are the only facts that exist.
""".strip()


ACCORD_SUMMARY_MAX_CHARS = 2000
ACCORD_ITEM_MAX_CHARS = 100

# Bookkeeping fields of a memory entry, not part of what the team agreed.
_SUMMARY_META_KEYS = {"id", "key", "room", "room_name", "created_by", "created_at", "updated_at",
                      "updated_by", "version", "etag", "slug", "task"}


def _summary_text(obj: Any) -> str:
    """Flatten whatever `mycelium memory get context/summary/<slug> --json` returned (a wrapper
    with a `value`, a JSON string, nested points/terms/checks, or plain markdown) into one line."""
    if obj is None:
        return ""
    if isinstance(obj, str):
        text = obj.strip()
        if text[:1] in "{[":
            try:
                return _summary_text(json.loads(text))
            except ValueError:
                pass
        return text
    if isinstance(obj, dict):
        if "value" in obj:
            return _summary_text(obj["value"])
        parts = []
        for k, v in obj.items():
            if k in _SUMMARY_META_KEYS:
                continue
            t = _summary_text(v)
            if t:
                parts.append(f"{k}: {t}")
        return "; ".join(parts)
    if isinstance(obj, (list, tuple)):
        return "; ".join(t for t in (_summary_text(v) for v in obj) if t)
    return str(obj)


# The conductor's markdown summary: its `## ` sections, in the order they go into the concord's ask
# (most important first, so a cut at the cap loses the least useful part), and the label each gets.
_SUMMARY_SECTIONS = (
    ("what it's for", "Objective"),
    ("what gets delivered", "Deliverable"),
    ("constraints", "Constraints"),
    ("assumptions", "Assumptions"),
    ("how we'll check", "Checks"),
    ("open items", "Open"),
    ("words", "Terms"),
    ("parts of the work", "Work"),
    ("out of scope", "Out of scope"),
)
_POINT_ID = re.compile(r"^\*\*(p\d+)\*\*\s*")


def _short(text: str, limit: int = ACCORD_ITEM_MAX_CHARS) -> str:
    """First sentence of `text`, without stray quotes, at most `limit` characters."""
    text = re.sub(r"\s+", " ", text).strip().strip('"').strip()
    m = re.match(r"(.+?[.!?])[\"']?(\s|$)", text)
    if m and len(m.group(1)) >= 20:
        text = m.group(1)
    text = text.rstrip(".").strip()
    if len(text) > limit:
        cut = text[: limit - 3]
        cut = cut[: cut.rfind(" ")] if " " in cut else cut   # end on a whole word
        text = cut.rstrip(" ,;:") + "..."
    return text


def _markdown_sections(markdown: str) -> Dict[str, List[Tuple[str, List[str]]]]:
    """`## ` section title (lower case) -> its top-level bullets, each with its sub-bullets.
    Anything before the first section (the title, the echoed ask, "Worked out by") is dropped."""
    sections: Dict[str, List[Tuple[str, List[str]]]] = {}
    current: Optional[List[Tuple[str, List[str]]]] = None
    for line in markdown.splitlines():
        if line.startswith("## "):
            current = sections.setdefault(line[3:].strip().lower(), [])
        elif current is None:
            continue
        elif re.match(r"^- ", line):
            current.append((line[2:].strip(), []))
        elif re.match(r"^\s+- ", line) and current:
            current[-1][1].append(line.strip()[2:].strip())
        elif not line.strip() or line.startswith("discuss it:"):
            current = None if line.startswith("discuss it:") else current
    return sections


def _condense_summary_markdown(markdown: str, max_chars: int = ACCORD_SUMMARY_MAX_CHARS) -> Optional[str]:
    """The conductor's `# Shared summary` markdown as one line of labelled clauses
    (`Objective: ...; ... Constraints: ...`) of at most `max_chars`, or None if it has none of the
    known sections. Whole items are kept or left out, in section order, so nothing is cut mid-word."""
    sections = _markdown_sections(markdown)
    if not any(key in sections for key, _ in _SUMMARY_SECTIONS):
        return None

    point_text: Dict[str, str] = {}
    for items in sections.values():
        for head, subs in items:
            m = _POINT_ID.match(head)
            if m:
                rest = head[m.end():]
                if subs:   # "said in different words by ...": the first wording stands for all
                    rest = subs[0].split(":", 1)[-1]
                point_text[m.group(1)] = _short(re.sub(r"\(stated by [^)]*\)", "", rest), 45)

    def item(section: str, head: str, subs: List[str]) -> Optional[str]:
        head = _POINT_ID.sub("", head)
        if section == "words":
            m = re.match(r"\*\*(.+?)\*\*\s*(.*)", head)
            term, rest = (m.group(1), m.group(2)) if m else ("", head)
            if subs or "different senses" in rest:
                return f"{term} (meaning differs by lens)"
            rest = re.sub(r"\s*\([^)]*\)\s*$", "", rest.lstrip(": "))   # drop "(who said it)"
            return f"{term} = {_short(rest)}" if term else _short(rest)
        if section == "open items":
            # Every lens states its own points, so "only one person said this" is the normal case;
            # reworded points and words with several senses are already marked in their sections.
            if head.lower().startswith(("only one person said this", "said in different words",
                                        "a word used in different senses")):
                return None
            label, _, ids = head.partition(":")
            found = [point_text[i] for i in re.findall(r"\bp\d+\b", ids) if i in point_text]
            return f"{label.strip()}: {', '.join(found)}" if found else _short(head)
        if section == "how we'll check" and re.search(r"outside my (lens|scope)|will not be checking", head, re.I):
            return None
        m = re.match(r"said in different words by ([^.]+)\.", head)
        if m and subs:
            return f"{_short(subs[0].split(':', 1)[-1])} ({m.group(1).strip()})"
        who = re.search(r"\(stated by [^:]*:\s*([^)]+)\)", head) or re.search(r"\(([a-z, ]+?)(;[^)]*)?\)\s*$", head)
        body = re.sub(r"\s*\([^)]*\)\s*$", "", head)
        return f"{_short(body)} ({who.group(1).strip()})" if who else _short(body)

    out = ""
    for key, label in _SUMMARY_SECTIONS:
        clause = ""
        for part in (t for t in (item(key, h, s) for h, s in sections.get(key, [])) if t):
            candidate = f"{clause}; {part}" if clause else f"{label}: {part}"
            if len(out) + len(candidate) + 2 > max_chars:   # +2 for ". " / the final "."
                continue   # a later, shorter item of this section may still fit
            clause = candidate
        if clause:
            clause += "" if clause.endswith("...") else "."
            out = f"{out} {clause}" if out else clause
    return out or None


def format_accord_summary(summary: Any, max_chars: int = ACCORD_SUMMARY_MAX_CHARS) -> Optional[str]:
    """A short, one-line, mention-free version of the accord's shared summary to put in the
    concord's ask, or None when there is nothing usable.

    The conductor saves `{"value": {"text": "<markdown>"}}` whose first ~1,400 characters echo the
    accord's own ask; that part is dropped and the agreed sections are condensed, so the cap is
    spent on what the specialists agreed rather than on the prompt they were given."""
    raw = summary
    while isinstance(raw, dict) and ("value" in raw or "text" in raw):   # {"value": {"text": md}}
        raw = raw["value"] if "value" in raw else raw["text"]
    text = _condense_summary_markdown(raw, max_chars) if isinstance(raw, str) else None
    if text is None:
        text = _summary_text(summary)
    text = re.sub(r"\s+", " ", text).strip()
    # The ask is parsed by the conductor: an `@name` could wake or name a member, and `fixes=N`
    # is read from anywhere in the ask, so neither may come from the summary text.
    text = text.replace("@", "")
    text = re.sub(r"\bfixes\s*=", "fixes:", text, flags=re.I)
    if not text:
        return None
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def build_negotiation_question(topic: Dict[str, Any], agreed: Optional[str] = None) -> str:
    """The one-line question handed to `mycelium board coordinate ... conductor "concord ...: <this>"`.

    `agreed` is the accord's shared summary (see format_accord_summary), so the concord negotiates
    on the framing the four specialists just agreed instead of the raw post alone."""
    title = build_task_title(topic)
    body = (topic.get("content") or topic.get("body") or topic.get("text") or "").strip()
    # concord's ask is itself one CLI argument; keep it short and point at the task body for detail.
    snippet = body[:300] + ("..." if len(body) > 300 else "")
    question = f"{title} — {snippet}" if snippet else title
    if agreed:
        question += f" | Agreed framing from the accord (judge options against it): {agreed}"
    # No SCOPE marker here: the conductor quotes the ask inline in its turns, where it would show in SCOPE's
    # Conversation tab. The agents get the marker from room memory instead (MyceliumClient.set_scope_marker).
    return question

def build_accord_question(topic: Dict[str, Any], cfg: BridgeConfig) -> str:
    """The ask handed to `mycelium board coordinate ... conductor "accord ...: <this>"`.

    Ported from v2's mission message: the shared mission, the topic and scenario, the goal and the
    rules (the per-agent lenses are left out: the accord and each agent's SOUL.md cover them), reworded for an accord (agree on WHAT is being decided and how
    it will be judged, before the concord picks the answer). v2's CLI rules and its 5-round
    budget are left out: the agents' SOUL.md / SKILL.md cover the CLI, and the conductor sets
    the round budget."""
    title = build_task_title(topic)
    body = (topic.get("content") or topic.get("body") or topic.get("text") or "").strip()
    facts = cfg.scenario_facts.strip()
    facts_block = f"\nFixed facts: {facts}\n" if facts else ""
    return f"""Shared mission:
Agree on what this Moltbook SubMolt topic is really asking, and how a recommendation for it will be judged, before the negotiation starts.

Topic:
{title}

Scenario:
{body}
{facts_block}
Goal:
State the objective, the constraints and assumptions, what the key terms mean and how you would check them, each from your own lens, so the later negotiation can reach a practical recommendation.

Rules:
- STRICT ROLE ISOLATION: state points ONLY within your assigned domain. Never evaluate, police, or reject another agent's criteria (e.g. studentlife must NOT block on emergency funds or salaries; careermax must NOT block on family financial ceilings).
- NO EXTERNAL ACTORS: There is NO outside university representative, admissions dean, or external document source. Do NOT roleplay emailing or waiting on outside verification. The options described in the scenario are the ONLY facts that exist.
- DISCRETE OPTIONS: Do not demand custom unlisted figures (e.g., $15k instead of $5k, or $60k salaries). Work with the options and figures given.
- CONVERGENCE PRIORITY: Aim to settle on one shared reading of the question quickly; a missing figure is an open item, not a blocker.""".strip()


BEST_FOUND_MARKER = "Best found, below the bar"   # the conductor's wording when not everyone meets the bar


def decision_outcome(decision: Any) -> Dict[str, Any]:
    """Whether the concord ended in agreement, read from the conductor's decision record.

    Mycelium's conductor saves every concord as a decision, whether every member meets the bar
    (`agreed`) or the round budget ran out on the best option found. Its `meta.decision` carries
    `agreed` and, for a best found, `short`: each member still below the bar, with their reason.
    A record without that meta falls back to the conductor's text. Returns
    {"agreed": True | False | None (unknown), "pick": label, "short": [{"member", "why", "placed"}]}.
    """
    record = decision if isinstance(decision, dict) else {}
    meta = (record.get("meta") or {}).get("decision") or {}
    value = record.get("value")
    text = str((value or {}).get("text") if isinstance(value, dict) else value or "")
    agreed = meta.get("agreed") if isinstance(meta.get("agreed"), bool) else None
    if agreed is None and text:
        agreed = BEST_FOUND_MARKER not in text
    short = [
        {"member": str(s.get("member") or ""), "why": str(s.get("why") or ""), "placed": s.get("placed")}
        for s in meta.get("short") or [] if isinstance(s, dict) and s.get("member")
    ]
    return {"agreed": agreed, "pick": meta.get("pick"), "short": short}


def describe_outcome(outcome: Dict[str, Any]) -> str:
    """The outcome as one line for the summariser, which must not present a best found as a consensus."""
    if outcome.get("agreed") is True:
        return "AGREED: every member meets the bar for the chosen option."
    if outcome.get("agreed") is False:
        who = "; ".join(f"{s['member']} ({s['why'].rstrip('.')})" if s["why"] else s["member"]
                        for s in outcome.get("short") or []) or "some members"
        return (f"NOT AGREED: the round budget ran out. Option {outcome.get('pick') or '?'} is the best found, "
                f"still below the bar for: {who}. Report this as no consensus.")
    return "UNKNOWN: the decision record does not say whether every member meets the bar."


def build_root_comment(consensus_text: str, outcome: Dict[str, Any]) -> str:
    """The Moltbook root comment. A best found is labelled as no consensus by the bridge itself, not only
    by the summariser's wording, and names the members still below the bar."""
    if outcome.get("agreed") is False:
        names = ", ".join(s["member"] for s in outcome.get("short") or []) or "some members"
        return (f"### Negotiation Result: No Consensus\n\n"
                f"**No consensus:** the panel's best option is still below the bar for {names}.\n\n"
                f"{consensus_text}")
    return f"### Negotiation Consensus Summary\n\n{consensus_text}"


def publish_complete(summary: Dict[str, Any]) -> bool:
    """True only if the consensus summary and every agent reply were posted to Moltbook."""
    p = (summary or {}).get("published") or {}
    return bool(p.get("root")) and not p.get("failed_replies")


def kickoff_comment(task_row_id: str = "", rerun: bool = False) -> str:
    """Kickoff comment. It carries the board task id and the UTC start time so the text is unique
    per post (Moltbook may hide repeated identical comments) and readers can match it to a run."""
    ref = f" (task {task_row_id}, started {utc_now()})" if task_row_id else f" (started {utc_now()})"
    tail = ("A public-safe summary will be posted only if the group reaches agreement."
            if rerun else "A public-safe summary will be posted here after the group converges.")
    return sanitize_public_text(f"""
AI negotiation started{ref}.

Four agents are reviewing this topic from finance, career value, student experience, and risk perspectives. {tail}
""")


class MoltbookMyceliumBridge:
    def __init__(self, cfg: BridgeConfig):
        if not isinstance(cfg, BridgeConfig):
            raise TypeError("cfg must be BridgeConfig; check for a trailing comma in make_config_from_env()")
        if not cfg.moltbook_api_key:
            raise ValueError("MOLTBOOK_API_KEY is required")
        if not cfg.mycelium_base_url:
            raise ValueError("MYCELIUM_BASE_URL is required")
        self.cfg = cfg
        self.state = BridgeState(cfg.state_path)
        self.moltbook = MoltbookClient(cfg.moltbook_api_key, cfg.moltbook_base_url, state=self.state)
        self.mycelium = MyceliumClient(cfg.mycelium_base_url, cfg.mycelium_sender_handle)
        self.current_task_row_id: Optional[str] = None
        self.current_task_created_at: Optional[str] = None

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
        return [p for p in posts if p.get("id") and self.state.needs_run(str(p["id"]))]

    def process_topic_by_id(self, post_id: str):
        return self.process_topic(self.get_topic_by_id(post_id))

    # SCOPE groups: a run is one `moltbook_topic_negotiation` graph whose children are one task span per phase,
    # in order: moltbook_fetch_topic, accord, concord, summarize, moltbook_publish. The agents' own turns join the
    # accord / concord spans (see observability.PHASES). The Moltbook kickoff comment is posted while the concord
    # runs, so it sits in the concord group.

    def trigger_mycelium(self, topic: Dict[str, Any]) -> Dict[str, Any]:
        """Run the accord (when enabled), then open the concord without waiting for its decision."""
        row_id, agreed = self.run_accord_phase(topic)
        return self.open_concord(topic, row_id, agreed)

    def _new_board_task(self, topic: Dict[str, Any]) -> str:
        row_id = self.mycelium.new_task(self.cfg.mycelium_room, build_task_title(topic), build_task_body(topic, self.cfg))
        if not row_id:
            raise RuntimeError(f"Failed to create a board task for topic {topic.get('id')!r}")
        return row_id

    @traced("task", "accord")
    def run_accord_phase(self, topic: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        """Create the board task and, when the accord is enabled, run it. Returns (row id, agreed framing).
        With the accord off the task is created by the concord phase instead, so this span stays empty."""
        if not self.cfg.accord_enabled:
            return None, None
        row_id = self._new_board_task(topic)
        self.mycelium.set_scope_marker(self.cfg.mycelium_room, row_id, scope_marker())   # parent= the accord span
        question = build_accord_question(topic, self.cfg)
        agreed = format_accord_summary(self.run_accord(row_id, question))
        print(f"Concord will use the accord's framing: {agreed}" if agreed
              else "Concord runs without an accord framing (none was saved).")
        self._replay_thread(row_id, question)
        return row_id, agreed

    def open_concord(self, topic: Dict[str, Any], row_id: Optional[str], agreed: Optional[str]) -> Dict[str, Any]:
        """Open the conductor's concord on the task (creating the task when no accord ran)."""
        row_id = row_id or self._new_board_task(topic)
        self.mycelium.set_scope_marker(self.cfg.mycelium_room, row_id, scope_marker())   # parent= the concord span
        question = build_negotiation_question(topic, agreed)
        opened = self.mycelium.coordinate(
            self.cfg.mycelium_room, row_id, tuple(self.cfg.agent_handles), question,
            fixes=self.cfg.concord_fixes,
        )
        if not opened:
            raise RuntimeError(f"Failed to open the conductor negotiation on task '{row_id}'")
        self.current_task_row_id = row_id
        self.current_task_created_at = utc_now()
        self.current_concord_question = question
        return {"room_name": self.cfg.mycelium_room, "task_row_id": row_id}

    @traced("task", "concord", redact=("on_open",))
    def run_concord_phase(self, topic: Dict[str, Any], post_id: str, row_id: Optional[str],
                          agreed: Optional[str], on_open: Any = None) -> Dict[str, Any]:
        """Open the concord, call `on_open(session)` (state, kickoff comment), wait for the decision."""
        session = self.open_concord(topic, row_id, agreed)
        if on_open:
            on_open(session)
        return self.poll_for_summary(topic, post_id)

    def _replay_thread(self, row_id: str, mission: str) -> None:
        """SCOPE: replay the task thread's messages not replayed yet as `*.agent` spans in the current phase.
        The four agents trace their own turns (scope_observe plugin), so only untraced senders (the conductor,
        the bridge) are replayed, unless OBSERVE_REPLAY_AGENT_TURNS=true. Never raises."""
        if not tracing_enabled():
            return
        try:
            messages = self.mycelium.task_messages(self.cfg.mycelium_room, row_id, limit=200)
            self._replay_messages(messages, mission)
        except Exception as exc:
            print(f"WARN: SCOPE trajectory tracing skipped: {exc}")

    def _replay_live(self, row_id: str, mission: str) -> None:
        """SCOPE: while a phase runs, replay the thread's new messages on each poll.

        Replaying only at the end of a phase left SCOPE's Live Sessions view with nothing new for
        minutes at a time: the conductor's turns arrived in one burst, and SCOPE treats a session
        idle for 5 minutes as finished, so a long concord could drop out of the live view while it
        ran. The spans still sit at each message's real time (observability._pin_active_span_time)
        and in the current phase's group. Never raises."""
        if not tracing_enabled():
            return
        try:
            self._replay_messages(self.mycelium.task_messages_untraced(self.cfg.mycelium_room, row_id), mission)
        except Exception as exc:
            print(f"WARN: SCOPE live replay skipped: {exc}")

    def _replay_messages(self, messages: List[Dict[str, Any]], mission: str) -> None:
        try:
            seen = self.__dict__.setdefault("_replayed", set())
            keep_agents = (os.getenv("OBSERVE_REPLAY_AGENT_TURNS") or "").strip().lower() in ("1", "true", "yes", "on")
            agents = {h.lower() for h in self.cfg.agent_handles}
            fresh = []
            for m in messages or []:
                if not isinstance(m, dict):
                    continue
                sender = str(m.get("sender_handle") or m.get("sender") or m.get("from") or "")
                key = str(m.get("id") or (m.get("created_at"), sender, str(m.get("content"))[:80]))
                if key in seen:
                    continue
                seen.add(key)
                if keep_agents or sender.lower() not in agents:
                    fresh.append(m)
            record_room_trajectory(fresh, mission)
        except Exception as obs_exc:  # telemetry must never break the pipeline
            print(f"WARN: SCOPE trajectory tracing skipped: {obs_exc}")

    def topology(self) -> Dict[str, Any]:
        """Who talks to whom, as SCOPE's `gen_ai.ioa.graph` ({nodes, edges}). The bridge opens the accord and
        the concord on the conductor, the conductor works with each specialist in turn (they never address one
        another), and the bridge calls the summariser at the end. Node ids are the agent ids SCOPE records."""
        bridge = self.cfg.mycelium_sender_handle
        roles = {
            bridge: "The Moltbook bridge: opens the board task, the accord and the concord, then summarises",
            "conductor": "Mycelium's conductor: runs the accord and the concord turn by turn",
            "consensus_summarizer": "The bridge's LLM call that writes the public summary and per-agent comments",
        }
        roles.update({h: f"Hermes specialist agent {h}" for h in self.cfg.agent_handles})
        nodes = {n: {"id": n, "name": n, "data": d, "metadata": None} for n, d in roles.items()}
        edges = [{"source": bridge, "target": "conductor", "data": "opens the accord / concord", "conditional": False}]
        for h in self.cfg.agent_handles:
            edges.append({"source": "conductor", "target": h, "data": "asks for a turn", "conditional": False})
            edges.append({"source": h, "target": "conductor", "data": "replies", "conditional": False})
        edges.append({"source": bridge, "target": "consensus_summarizer", "data": "summarises the decision",
                      "conditional": False})
        return {"nodes": nodes, "edges": edges}

    def declare_topology(self) -> None:
        """Put the topology on the active graph span, so SCOPE draws it instead of guessing hand-offs from the
        order agent calls start in (which drew e.g. riskanalyst -> consensus_summarizer)."""
        # SCOPE finds the declared graph by the graph span's own `application_id`, which the SDK sets only on
        # `session.start`; without it SCOPE falls back to guessing.
        annotate(**{"gen_ai.ioa.graph": json.dumps(self.topology()),
                    "application_id": os.getenv("OBSERVE_APP_NAME") or "moltbook-mycelium-poc"})

    @traced("task", "moltbook_fetch_topic")
    def fetch_topic(self, post_id: str) -> Dict[str, Any]:
        return self.get_topic_by_id(post_id)

    @traced("task", "summarize", redact=("consensus_payload",))
    def summarize_phase(self, consensus_payload: Dict[str, Any]) -> Dict[str, Any]:
        """The summariser's call, in its own SCOPE group (its input is the whole thread, recorded by its agent span)."""
        return self.summarize_consensus_for_moltbook(
            {k: v for k, v in consensus_payload.items() if k != "baseline_snapshot"})

    def run_accord(self, row_id: str, question: str) -> Optional[Dict[str, Any]]:
        """Have the four specialists agree on what the question means (`accord`) before they
        negotiate an answer (`concord`). Waits for the conductor to save its shared summary and
        returns it (the caller feeds it into the concord's ask).
        Best effort: if the accord cannot be opened or does not finish in time, log it and
        return None so the concord goes ahead anyway rather than losing the topic."""
        if not self.mycelium.coordinate(
            self.cfg.mycelium_room, row_id, tuple(self.cfg.agent_handles), question, phase="accord",
        ):
            print(f"WARN: could not open the accord on task '{row_id}'; going straight to concord.")
            return None
        started = time.time()
        while time.time() - started <= self.cfg.accord_timeout_seconds:
            try:
                summary = self.mycelium.accord_summary(self.cfg.mycelium_room, row_id)
                if summary:
                    print(f"Accord complete on task '{row_id}' after {int(time.time() - started)}s.")
                    return summary
            except Exception as exc:
                print(f"WARN: accord poll error on '{row_id}': {exc}")
            print(f"Waiting for the accord on {row_id}, elapsed={int(time.time() - started)}s")
            self._replay_live(row_id, question)
            time.sleep(self.cfg.poll_interval_seconds)
        print(f"WARN: accord on '{row_id}' did not finish in {self.cfg.accord_timeout_seconds}s; continuing to concord.")
        return None

    def poll_for_summary(self, topic: Dict[str, Any], post_id: str) -> Dict[str, Any]:
        """Wait for the conductor's `concord` run on the current task to save its decision."""
        started = time.time()
        row_id = getattr(self, "current_task_row_id", None)
        if not row_id:
            return {
                "topic": topic,
                "room": self.cfg.mycelium_room,
                "task_row_id": "none",
                "decision": {},
                "messages": [],
                "expected_agents": list(self.cfg.agent_handles),
                "status": "session_failed_no_task_id",
            }

        consecutive_poll_errors = 0

        while True:
            elapsed = time.time() - started
            try:
                decision = self.mycelium.decision(self.cfg.mycelium_room, row_id)
                consecutive_poll_errors = 0
            except Exception as poll_exc:
                consecutive_poll_errors += 1
                print(f"⚠️ Mycelium poll error (attempt {consecutive_poll_errors}/5): {poll_exc}")
                if consecutive_poll_errors >= 5:
                    return {
                        "topic": topic,
                        "room": self.cfg.mycelium_room,
                        "task_row_id": row_id,
                        "decision": {},
                        "messages": [],
                        "expected_agents": list(self.cfg.agent_handles),
                        "status": "session_failed_network_unreachable",
                    }
                time.sleep(self.cfg.poll_interval_seconds)
                continue

            print(
                f"Polling task {row_id}: decision {'saved' if decision else 'not yet saved'}, "
                f"elapsed={int(elapsed)}s"
            )

            if decision:
                messages = self.mycelium.task_messages(self.cfg.mycelium_room, row_id, limit=200)
                # SCOPE: the concord's messages (the accord's were replayed in its own group)
                self._replay_messages(messages, getattr(self, "current_concord_question", "")
                                      or build_negotiation_question(topic))
                return {
                    "topic": topic,
                    "room": self.cfg.mycelium_room,
                    "task_row_id": row_id,
                    "decision": decision,
                    "messages": messages,
                    "expected_agents": list(self.cfg.agent_handles),
                    "status": "session_complete",
                }

            if elapsed > self.cfg.negotiation_timeout_seconds:
                return {
                    "topic": topic,
                    "room": self.cfg.mycelium_room,
                    "task_row_id": row_id,
                    "decision": {},
                    "messages": [],
                    "expected_agents": list(self.cfg.agent_handles),
                    "status": "bridge_timeout_no_public_summary",
                }

            print("Waiting for the four-agent negotiation to converge...")
            self._replay_live(row_id, getattr(self, "current_concord_question", "")
                              or build_negotiation_question(topic))
            time.sleep(self.cfg.poll_interval_seconds)

    @traced("graph", "moltbook_topic_negotiation", session=True)
    def process_topic(self, topic: Dict[str, Any]) -> Dict[str, Any]:
        post_id = str(topic["id"])
        set_post_id(post_id)
        self.declare_topology()
        before = dict(self.state.get_topic(post_id))      # filled when an earlier run was cut short
        self.state.mark_topic(post_id, status="picked", topic=topic, attempts=before.get("attempts", 0) + 1)

        def on_open(session: Dict[str, Any]) -> None:
            self.state.mark_topic(post_id, status="triggered_mycelium", mycelium_session=session)
            if before.get("status") != "kickoff_posted":
                self.moltbook.post_kickoff(post_id, kickoff_comment(session.get("task_row_id", "")))
            self.state.mark_topic(post_id, status="kickoff_posted")

        if before.get("status") == "negotiated":      # the agents are done; only the summary or the publishing is left
            payload = before["session_result"]
        else:
            row_id, agreed = self.run_accord_phase(topic)
            payload = self.run_concord_phase(topic, post_id, row_id, agreed, on_open=on_open)
        if payload.get("status") != "session_complete":
            self.state.mark_topic(
                post_id,
                status=payload.get("status"),
                final_summary=None,
                session_result=payload,
            )
            print("Session did not complete; no final Moltbook summary will be published.")
            return self.state.get_topic(post_id)

        self.state.mark_topic(post_id, status="negotiated", session_result=payload)
        summary = self.summarize_phase(payload)
        self.state.mark_topic(post_id, status="publishing")
        summary = self.publish_summarized_result(post_id, payload, summary)
        self.state.mark_topic(
            post_id,
            status="final_posted" if publish_complete(summary) else "publish_incomplete",
            final_summary=summary,
            session_result=payload,
        )
        return self.state.get_topic(post_id)

    def get_topic_by_id(self, post_id: str, limit: int = 100):
        self.ensure_submolt()
        posts = self.moltbook.list_submolt_posts(self.cfg.submolt_name, limit=limit)
        for topic in posts:
            if str(topic.get("id")) == str(post_id):
                return topic
        # Not among the configured submolt's newest posts: it may be older, or in another submolt
        # (e.g. a post picked from any submolt to replay as a scenario). Fetch it by id.
        try:
            topic = self.moltbook.get_post(post_id)
        except Exception as exc:
            raise ValueError(f"No topic found with id: {post_id} ({exc})") from exc
        if str(topic.get("id")) != str(post_id):
            raise ValueError(f"No topic found with id: {post_id}")
        return topic

    def fetch_proxy_usage(self, api_key: str, user_id: str) -> Dict[str, Any]:
        """
        Fetch cumulative spend and token usage from LiteLLM proxy via /user/info using Decimal precision.
        """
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
            print(f"Proxy query network erro: {e}")
            
        return {"total_tokens": 0, "spend": Decimal("0.0")}

    def get_proxy_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Captures total user account spend baselines across Key 1 (CE/Summariser) and Key 2 (Hermes Cluster)."""
        key1 = self.cfg.litellm_api_key
        user_id_1 = self.cfg.litellm_user_id1

        key2 = self.cfg.litellm_api_key2
        user_id_2 = self.cfg.litellm_user_id2

        snapshot = {}
        
        # Key 1 Baseline (Mycelium CE & Summariser workload)
        snapshot["key1_cluster"] = self.fetch_proxy_usage(key1, user_id=user_id_1)

        # Key 2 Baseline (Hermes 4-Agent Cluster workload)
        snapshot["hermes_cluster"] = self.fetch_proxy_usage(key2, user_id=user_id_2)

        # Safeguard null entries
        for k, v in snapshot.items():
            if not v or "spend" not in v:
                snapshot[k] = {"total_tokens": 0, "spend": Decimal("0.0")}
            
        return snapshot

    def print_token_audit(self, baseline_snapshot: Dict[str, Dict[str, Any]]):
        """Calculates and prints micro-cent spend deltas and reverse-engineered token counts."""
        # 1. Take final snapshot
        final_snapshot = self.get_proxy_snapshot()
        
        # 2. Calculate Key 1 Delta (CE / Sonnet workload)
        k1_final = final_snapshot.get("key1_cluster", {})
        k1_base = baseline_snapshot.get("key1_cluster", {})
        key1_cost = k1_final.get("spend", Decimal("0")) - k1_base.get("spend", Decimal("0"))
        key1_tokens = k1_final.get("total_tokens", 0) - k1_base.get("total_tokens", 0)
        
        if key1_tokens <= 0 and key1_cost > Decimal("0"):
            key1_tokens = estimate_tokens_from_spend(key1_cost, model_family="sonnet")

        # 3. Calculate Key 2 Delta (Hermes Gemini workload)
        hermes_final = final_snapshot.get("hermes_cluster", {})
        hermes_base = baseline_snapshot.get("hermes_cluster", {})
        hermes_cost = hermes_final.get("spend", Decimal("0")) - hermes_base.get("spend", Decimal("0"))
        hermes_tokens = hermes_final.get("total_tokens", 0) - hermes_base.get("total_tokens", 0)
        
        if hermes_tokens <= 0 and hermes_cost > Decimal("0"):
            hermes_tokens = estimate_tokens_from_spend(hermes_cost, model_family="gemini")
            
        grand_total_tokens = key1_tokens + hermes_tokens
        grand_total_cost = key1_cost + hermes_cost

        # Apportion Hermes Cluster Usage equally among the 4 agent handles for the UI report
        agent_handles = getattr(self.cfg, "agent_handles", ["financeguard", "careermax", "studentlife", "riskanalyst"])
        num_agents = Decimal(str(len(agent_handles))) if agent_handles else Decimal("4")
        
        per_agent_cost = hermes_cost / num_agents if hermes_cost > Decimal("0") else Decimal("0")
        per_agent_tokens = hermes_tokens // int(num_agents) if hermes_tokens > 0 else 0
        
        # 4. Print Report
        print("\n" + "="*80)
        print(" 📊 SESSION RUN TOKEN & COST BREAKDOWN (DELTA TRACKING)")
        print("="*80)
        print(f" [User Key 1] Mycelium CE & Summariser : ~{key1_tokens:,} tokens | ${key1_cost:.8f}")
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
        force: bool = True,
    ) -> Dict[str, Any]:
        set_post_id(post_id)
        self.declare_topology()
        topic = self.fetch_topic(post_id)
        existing = self.state.get_topic(post_id)
        run_count = int(existing.get("run_count", 0)) + 1
        if self.state.has_seen_topic(post_id) and not force:
            raise ValueError(f"Topic {post_id} was already processed; use force=True")
        baseline_snapshot = self.get_proxy_snapshot()
        self.state.mark_topic(
            post_id,
            status="rerun_picked",
            rerun=True,
            run_count=run_count,
            topic=topic,
        )
        row_id, agreed = self.run_accord_phase(topic)

        def on_open(session: Dict[str, Any]) -> None:
            self.state.mark_topic(
                post_id,
                status="rerun_triggered_mycelium",
                mycelium_session=session,
                last_rerun_at=utc_now(),
                run_count=run_count,
            )
            if post_kickoff_comment:
                self.moltbook.post_kickoff(
                    post_id,
                    kickoff_comment(session.get("task_row_id", ""), rerun=True),
                )
                self.state.mark_topic(
                    post_id, status="rerun_kickoff_posted", run_count=run_count
                )

        payload = self.run_concord_phase(topic, post_id, row_id, agreed, on_open=on_open)
        if payload.get("status") == "session_complete":
             # Embed the baseline so the publisher can calculate the delta
             payload["baseline_snapshot"] = baseline_snapshot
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
            summary = self.publish_summarized_result(post_id, payload, summary)
            final_status = "rerun_final_posted" if publish_complete(summary) else "rerun_publish_incomplete"
        else:
            final_status = "rerun_complete_not_published"
            # Show what would have been posted, so a --no-publish run still shows how the outcome reads.
            print("Not published. The root comment would be:\n")
            print(build_root_comment(str(summary.get("consensus_outcome", "")).strip(),
                                     summary.get("negotiation_outcome") or {}))

        self.state.mark_topic(
            post_id,
            status=final_status,
            final_summary=summary,
            session_result=payload,
            run_count=run_count,
        )
        return self.state.get_topic(post_id)

    def summarize_consensus_for_moltbook(self, consensus_payload):
        # The outcome is read from the decision record, not left to the summariser to infer: a best found
        # (round budget out, some members below the bar) must not be reported as a consensus.
        outcome = decision_outcome(consensus_payload.get("decision"))
        payload = {**consensus_payload, "negotiation_outcome": describe_outcome(outcome)}
        summary = summarize_for_moltbook(
            consensus_payload=payload,
            api_key=self.cfg.litellm_api_key,
            model=self.cfg.litellm_model,
            timeout=300,
        )
        summary["negotiation_outcome"] = outcome
        return summary

    @traced("task", "moltbook_publish", redact=("consensus_payload", "summary"))
    def publish_summarized_result(self, post_id: str, consensus_payload: Dict[str, Any],
                                  summary: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Extracts isolated agent outputs and posts them as nested sub-replies.
        Includes a console-print safeguard for demo purposes.
        `summary` is the summariser's result (from summarize_phase); it is made here when not given.
        """
        parent_comment_id: Optional[str] = None
        # What actually reached Moltbook (network or verification errors are caught below).
        published: Dict[str, Any] = {"root": False, "replies": [], "failed_replies": []}
        if summary is None:
            # 1. Create a clean payload copy for the LLM summarizer without proxy metadata
            llm_payload = {k: v for k, v in consensus_payload.items() if k != "baseline_snapshot"}
            # Digest raw telemetry via the LiteLLM extraction block
            summary = self.summarize_consensus_for_moltbook(llm_payload)
        summary = dict(summary)
        consensus_text = summary.get("consensus_outcome", "").strip()
        agent_comments = summary.get("agent_comments", [])

        # =========================================================
        # 🚨PRINT CONSENSUS TO COLAB CONSOLE FIRST
        # =========================================================
        print("\n" + "="*70)
        outcome = summary.get("negotiation_outcome") or {}
        if outcome.get("agreed") is False:
            print("⚠️  NO CONSENSUS: BEST OPTION FOUND, STILL BELOW THE BAR FOR "
                  + (", ".join(s["member"] for s in outcome.get("short") or []) or "SOME MEMBERS").upper())
        else:
            print("🏆 FINAL NEGOTIATION CONSENSUS REACHED 🏆")
        print("="*70)
        print(f"\n{consensus_text}\n")
        print("-" * 70)
        print("INDIVIDUAL AGENT PERSPECTIVES:")
        for item in agent_comments:
            print(f"\n>> {item.get('agent').upper()}:")
            print(item.get('comment'))
        print("="*70 + "\n")

        # Publish Primary Core Summary under Root Client Identity
        root_comment_content = build_root_comment(consensus_text, outcome)

        try:
            print("Attempting to publish primary root consensus node to Moltbook...")
            root_response = self.moltbook.comment_on_post(post_id=post_id, content=root_comment_content)
            # 3. Pull out the assigned comment ID to anchor the threaded tree
            parent_comment_id = root_response.get("comment", {}).get("id")
            if not parent_comment_id:
                print("CRITICAL: Root comment node returned no valid ID. Defaulting to flat fallback layout.")
                summary["published"] = published
                return summary

            print(f"Root comment created (ID: {parent_comment_id}). Waiting until it shows on the post...")
            published["root"] = self.moltbook.went_public(post_id, root_response, wait_seconds=12)

        except Exception as e:
            # Catch the 400 Incorrect Answer error so the Colab cell finishes gracefully!
            print(f"\n[DEMO WARNING] Moltbook Root comment posting failed (Verification/CAPTCHA error): {e}")
            print("The consensus was successfully generated and printed above.")
            published["failed_replies"] = [item.get("agent", "") for item in agent_comments]
            summary["published"] = published
            return summary      # without the root comment, the replies would stand alone on the post

        # Each agent replies under the root comment.
        agent_token_map = {
            "financeguard": os.getenv("MOLTBOOK_API_KEY_FINANCEGUARD"),
            "careermax": os.getenv("MOLTBOOK_API_KEY_CAREERMAX"),
            "studentlife": os.getenv("MOLTBOOK_API_KEY_STUDENTLIFE"),
            "riskanalyst": os.getenv("MOLTBOOK_API_KEY_RISKANALYST")
        }

        sent = []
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
                    verify_ssl=self.moltbook.verify_ssl,
                    account=raw_handle,
                    state=self.state
                )
            else:
                identity_client = self.moltbook

            try:
                print(f"Publishing child node perspective for agent identity: [{raw_handle}]...")
                response = identity_client.comment_on_post(
                    post_id=post_id,
                    content=comment_body,
                    parent_id=parent_comment_id
                )
                sent.append((raw_handle, response))
                time.sleep(6.0)
            except Exception as e:
                published["failed_replies"].append(raw_handle)
                print(f"Failed to post independent identity reply for {raw_handle}: {e}")

        for raw_handle, response in sent:
            public = self.moltbook.went_public(post_id, response)
            published["replies" if public else "failed_replies"].append(raw_handle)

        # summarizer_token_count = summary.get("token_usage", {}).get("total_tokens", 0)
        # self.print_token_audit(summarizer_tokens=summarizer_token_count)

        # Trigger token and cost audit right before returning
        baseline_snapshot = consensus_payload.get("baseline_snapshot", {})
        self.print_token_audit(baseline_snapshot=baseline_snapshot)

        summary["published"] = published
        if not publish_complete(summary):
            print(f"PUBLISH INCOMPLETE: summary posted={published['root']}, "
                  f"replies posted={published['replies']}, failed={published['failed_replies']}. "
                  f"Look at the post first: a re-run (process {post_id} --force) posts everything again.")
        return summary


def make_config_from_env() -> BridgeConfig:
    defaults = BridgeConfig()

    def env_or(name: str, fallback):
        return os.getenv(name, fallback)

    return BridgeConfig(
        moltbook_base_url=env_or("MOLTBOOK_BASE_URL", defaults.moltbook_base_url),
        moltbook_api_key=os.getenv("MOLTBOOK_API_KEY", ""),         
        submolt_name=env_or("MOLTBOOK_SUBMOLT", defaults.submolt_name),
        submolt_display_name=env_or("MOLTBOOK_SUBMOLT_DISPLAY", defaults.submolt_display_name),
        submolt_description=env_or("MOLTBOOK_SUBMOLT_DESCRIPTION", defaults.submolt_description),
        mycelium_base_url=os.getenv("MYCELIUM_BASE_URL", ""),        
        mycelium_room=env_or("MYCELIUM_ROOM", defaults.mycelium_room),
        mycelium_sender_handle=env_or("MYCELIUM_SENDER", defaults.mycelium_sender_handle),
        state_path=env_or("BRIDGE_STATE_PATH", defaults.state_path),
        accord_enabled=str(env_or("ACCORD_ENABLED", "1")).strip().lower() not in ("0", "false", "no", "off"),
        accord_timeout_seconds=int(env_or("ACCORD_TIMEOUT_SECONDS", defaults.accord_timeout_seconds)),
        concord_fixes=int(env_or("CONCORD_FIXES", defaults.concord_fixes)),
        litellm_api_key=os.getenv("LITELLM_API_KEY", ""),
        litellm_user_id1=os.getenv("LITELLM_USER_ID1", ""),
        litellm_api_key2=os.getenv("LITELLM_API_KEY2", ""),
        litellm_user_id2=os.getenv("LITELLM_USER_ID2", ""),         
        litellm_model=env_or("LITELLM_MODEL", defaults.litellm_model),
        scenario_facts=env_or("SCENARIO_FACTS", defaults.scenario_facts),
    )