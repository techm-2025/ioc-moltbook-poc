"""Run the vendored ACCORD merge script with its similarity check backed by the LiteLLM embeddings endpoint.

The upstream script scores "do these two points say the same thing" with a local MiniLM model when `sentence_transformers`
is installed, and with plain text matching otherwise. Text matching misses the same fact in different words (0.63 for two
sentences about the same scholarship). This launcher plugs the proxy's embedding model into the script's own `sim` object
(the seam it provides), then runs its normal command line. The vendored file is not modified.

    python accord_embed.py <path to accord_initiator.py> <the script's own arguments...>

Settings (environment): ACCORD_EMBEDDING_MODEL (default azure/text-embedding-3-small), ACCORD_EMBEDDING_URL (default: the
LITELLM_URL base + /embeddings), LITELLM_API_KEY, ACCORD_SIM_MERGE (glossary merge, default 0.70) and ACCORD_SIM_CLARIFY (lower edge of the
"near match" band that triggers a CLARIFY round, default 0.65). The script's own 0.72 / 0.55 were set for MiniLM: with this
embedding model short definitions such as "not applicable ..." score 0.6-0.7 whatever the term, so the 0.55 edge flagged every term.
The task-point merge threshold (GROUP_THRESHOLD, 0.72) is left as published. If the endpoint fails, the script falls back to text matching for that
call and a line goes to stderr.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.request
from typing import List, Sequence

DEFAULT_MODEL = "azure/text-embedding-3-small"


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
        self.model = model or os.environ.get("ACCORD_EMBEDDING_MODEL", "").strip() or DEFAULT_MODEL
        self.api_key = api_key or os.environ.get("LITELLM_API_KEY", "")
        self.timeout = timeout

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        req = urllib.request.Request(
            self.url, data=json.dumps({"model": self.model, "input": list(texts)}).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.load(resp)["data"]
        return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]


def install(module, embedder=None) -> None:
    """Point the module's `sim` at `embedder`; any failure of a call falls back to the script's text matching."""
    module.SIM_MERGE = float(os.environ.get("ACCORD_SIM_MERGE", "0.70"))
    module.SIM_CLARIFY = float(os.environ.get("ACCORD_SIM_CLARIFY", "0.65"))
    sim = module.sim
    sim._embedder, sim._tried = embedder or LiteLLMEmbedder(), True
    original = sim._vectors
    warned = []

    def vectors(texts):
        try:
            return original(texts)
        except Exception as exc:  # network, quota, bad answer: keep ACCORD running on text matching
            if not warned:                                  # once per process, not once per comparison
                warned.append(1)
                print(f"accord_embed: embeddings unavailable ({type(exc).__name__}: {str(exc)[:120]}), using text matching", file=sys.stderr)
            return None

    sim._vectors = vectors


def main(argv: Sequence[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    script = argv[0]
    spec = importlib.util.spec_from_file_location("accord_initiator_embed", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    install(module)
    return module.main(list(argv[1:]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
