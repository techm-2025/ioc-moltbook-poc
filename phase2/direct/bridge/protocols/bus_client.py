"""Client of the broadcast bus (../bus) the bridge uses to talk to the agents: POST /messages, GET /messages?after=N."""
from __future__ import annotations

from typing import Any, Dict, List, Tuple


class HttpBus:
    """Client of ../bus: POST /messages, GET /messages?after=N."""

    def __init__(self, base_url: str, session=None, timeout: float = 15.0) -> None:
        import requests
        self.base = base_url.rstrip("/")
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.timeout = timeout

    def post(self, sender: str, text: str) -> int:
        r = self.http.post(f"{self.base}/messages", json={"from": sender, "text": text}, timeout=self.timeout)
        r.raise_for_status()
        return int(r.json()["seq"])

    def fetch(self, after: int) -> Tuple[List[Dict[str, Any]], int]:
        r = self.http.get(f"{self.base}/messages", params={"after": after, "limit": 500}, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        return data["messages"], int(data["last"])

    def last(self) -> int:
        r = self.http.get(f"{self.base}/health", timeout=self.timeout)
        r.raise_for_status()
        return int(r.json()["last"])
