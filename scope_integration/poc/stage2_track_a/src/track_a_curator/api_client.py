from __future__ import annotations

import os
import random
import threading
import time
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import urlparse

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

# Hard-coded base URL: bare moltbook.com causes HTTP 307 redirects that strip Authorization headers.
MOLTBOOK_API_BASE = "https://www.moltbook.com/api/v1"
ALLOWED_HOST = "www.moltbook.com"
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class RetryableMoltbookError(RuntimeError):
    """Raised for HTTP 429 / 5xx / transient network errors to trigger tenacity backoff."""


class _TokenBucketRateLimiter:
    """Thread-safe client-side throttle to stay well under Moltbook's ~60 reads/min budget."""

    def __init__(self, max_requests_per_minute: int = 25) -> None:
        if max_requests_per_minute <= 0:
            raise ValueError("max_requests_per_minute must be > 0")
        self._min_interval = 60.0 / float(max_requests_per_minute)
        self._lock = threading.Lock()
        self._last_request_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if elapsed < self._min_interval:
                sleep_for = (self._min_interval - elapsed) + random.uniform(0.05, 0.25)
                time.sleep(sleep_for)
            self._last_request_ts = time.monotonic()


class ReadOnlyMoltbookClient:
    """
    Strictly passive (GET-only) Moltbook REST client.
    - Hard-codes https://www.moltbook.com/api/v1
    - Sends Authorization: Bearer <MOLTBOOK_API_KEY> only to www.moltbook.com
    - Disables automatic cross-host redirects so credentials cannot leak
    - Enforces client-side rate limiting + exponential backoff on 429/5xx
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        max_requests_per_minute: int = 25,
        timeout_seconds: float = 30.0,
        verify_ssl: Optional[bool] = None,
    ) -> None:
        resolved_key = (api_key or os.getenv("MOLTBOOK_API_KEY", "")).strip()
        if not resolved_key:
            raise ValueError("MOLTBOOK_API_KEY environment variable is required.")
        if resolved_key.lower().startswith("bearer "):
            resolved_key = resolved_key[7:].strip()

        if verify_ssl is None:
            verify_ssl = os.getenv("MOLTBOOK_VERIFY_SSL", "true").lower() not in {"0", "false", "no"}

        self.base_url = MOLTBOOK_API_BASE
        self._limiter = _TokenBucketRateLimiter(max_requests_per_minute=max_requests_per_minute)
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={
                "Authorization": f"Bearer {resolved_key}",
                "Accept": "application/json",
            },
            timeout=timeout_seconds,
            verify=verify_ssl,
            follow_redirects=False,  # Guardrail: prevent 307 redirect auth stripping/leakage
        )

    def __enter__(self) -> "ReadOnlyMoltbookClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _assert_safe_url(self, path: str) -> str:
        if not path.startswith("/"):
            raise ValueError(f"Path must be relative and start with '/': got {path!r}")
        full = f"{self.base_url}{path}"
        parsed = urlparse(full)
        if parsed.scheme != "https" or parsed.netloc != ALLOWED_HOST:
            raise ValueError(f"Blocked request to non-allowlisted target: {parsed.netloc}")
        return path

    @retry(
        retry=retry_if_exception_type((RetryableMoltbookError, httpx.TransportError)),
        wait=wait_random_exponential(multiplier=1.0, max=60.0),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Strictly GET-only request method. No POST/PATCH/DELETE methods exist on this class."""
        safe_path = self._assert_safe_url(path)
        self._limiter.wait()

        response = self._client.get(safe_path, params=params or {})

        if response.status_code in RETRYABLE_STATUS_CODES:
            retry_after = response.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                time.sleep(min(int(retry_after), 60))
            raise RetryableMoltbookError(
                f"Moltbook GET {safe_path} returned retryable HTTP {response.status_code}"
            )

        if 300 <= response.status_code < 400:
            raise RuntimeError(
                f"Unexpected redirect ({response.status_code}) on GET {safe_path}; "
                "refusing to follow to protect Authorization header."
            )

        if response.status_code >= 400:
            # Never log headers/tokens
            raise RuntimeError(
                f"Moltbook GET {safe_path} failed with HTTP {response.status_code}: "
                f"{response.text[:300]}"
            )

        return response.json()

    # -----------------------------------------------------------------------
    # Domain Read Helpers (Cursor Pagination)
    # -----------------------------------------------------------------------
    def iter_submolts(self, limit: int = 100, max_pages: int = 10) -> Iterator[Dict[str, Any]]:
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()

        for _ in range(max_pages):
            params: Dict[str, Any] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            payload = self.get_json("/submolts", params=params)
            items = payload.get("submolts") or payload.get("data") or []
            if not items:
                break
            for item in items:
                yield item

            has_more = bool(payload.get("has_more"))
            next_cursor = payload.get("next_cursor")
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def get_submolt_feed(
        self,
        submolt_name: str,
        sort: str = "top",
        limit: int = 20,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"sort": sort, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        return self.get_json(f"/submolts/{submolt_name}/feed", params=params)

    def get_post(self, post_id: str) -> Dict[str, Any]:
        return self.get_json(f"/posts/{post_id}")

    def get_all_post_comments(
        self,
        post_id: str,
        sort: str = "old",
        limit: int = 100,
        max_pages: int = 20,
    ) -> List[Dict[str, Any]]:
        """
        Fetches all top-level comment trees (each containing nested 'replies') using cursor pagination.
        """
        collected: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()

        for _ in range(max_pages):
            params: Dict[str, Any] = {"sort": sort, "limit": limit}
            if cursor:
                params["cursor"] = cursor
            payload = self.get_json(f"/posts/{post_id}/comments", params=params)
            batch = payload.get("comments", [])
            if not batch:
                break
            collected.extend(batch)

            has_more = bool(payload.get("has_more"))
            next_cursor = payload.get("next_cursor")
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return collected