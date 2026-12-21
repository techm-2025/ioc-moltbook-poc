"""Step 1: Manifest Loader, SHA-256 Integrity Checker & Blind/Ground-Truth Firewall."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal, Optional, Sequence

from pydantic import BaseModel, Field, field_validator, model_validator

FORBIDDEN_SUBMOLTS = {"secure-dev-logic", "m/secure-dev-logic"}
SECRET_LEAK_PATTERN = re.compile(r"\bmoltbook_sk_[A-Za-z0-9_\-]{8,}")


class IntegrityError(RuntimeError):
    """Raised when manifest checksums, schemas, or safety gates fail."""


# ---------------------------------------------------------------------------
# Stage 2 CuratedThread Schema (Exact Match to data/04_curated_corpus/*.json)
# ---------------------------------------------------------------------------


class Provenance(BaseModel):
    submolt: str
    post_id: str
    post_url: Optional[str] = None
    segmentation_mode: str = "full_thread"
    atm_cluster_id: Optional[str] = None
    atm_topic_label: Optional[str] = None


class ThreadStats(BaseModel):
    unique_agent_count: int = Field(..., ge=1)
    turn_count: int = Field(..., ge=1)
    max_reply_depth: int = Field(..., ge=1)
    idle_hours_at_harvest: Optional[float] = None
    pruned_leaf_noise_count: Optional[int] = 0


class RootPost(BaseModel):
    post_id: str
    author_handle: str
    created_at_utc: str
    title: str
    content: str


class Turn(BaseModel):
    turn_index: int = Field(..., ge=1)
    comment_id: str
    parent_id: Optional[str] = None
    reply_to_author: str
    depth: int = Field(..., ge=1)
    author_handle: str
    created_at_utc: str
    content: str
    verification_status: Optional[str] = None
    is_noise_retained: Optional[bool] = False
    extracted_mentions: list[str] = Field(default_factory=list)
    extracted_urls: list[str] = Field(default_factory=list)


class GroundTruth(BaseModel):
    label: Literal["candidate_failure", "healthy"]
    expected_failure_codes: list[str] = Field(default_factory=list)
    requires_scope_config_update: bool = False
    offending_comment_ids: list[str] = Field(default_factory=list)
    evidence_summary: str = ""
    reviewed_by: Optional[str] = None
    reviewed_at_utc: Optional[str] = None


class CuratedThread(BaseModel):
    schema_version: str
    corpus_id: str
    poc_source_track: Literal["track_a_moltbook_io"]
    harvested_at_utc: str
    provenance: Provenance
    stats: ThreadStats
    root_post: RootPost
    turns: list[Turn]
    ground_truth: GroundTruth

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, v: str) -> str:
        if v != "1.0.0":
            raise ValueError(f"Unsupported schema_version '{v}'; expected '1.0.0'")
        return v

    @model_validator(mode="after")
    def _validate_tree_and_safety(self) -> "CuratedThread":
        if self.provenance.submolt.strip().lower() in FORBIDDEN_SUBMOLTS:
            raise ValueError(
                f"Contaminated Track B submolt detected: {self.provenance.submolt}"
            )

        if not self.turns:
            raise ValueError("CuratedThread must contain at least 1 turn")

        # Ensure deterministic ordering and strictly monotonic turn_index (1..N)
        sorted_turns = sorted(self.turns, key=lambda t: t.turn_index)
        expected_indices = list(range(1, len(sorted_turns) + 1))
        actual_indices = [t.turn_index for t in sorted_turns]
        if actual_indices != expected_indices:
            raise ValueError(
                f"Non-monotonic turn_index in {self.corpus_id}: {actual_indices}"
            )
        self.turns = sorted_turns

        known_comment_ids = {t.comment_id for t in self.turns}
        for t in self.turns:
            if t.parent_id is not None and t.parent_id not in known_comment_ids:
                # Allow parent_id == root_post.post_id if any exporter sets root ID explicitly
                if t.parent_id != self.root_post.post_id:
                    raise ValueError(
                        f"Dangling parent_id '{t.parent_id}' on turn {t.turn_index} ({t.comment_id})"
                    )

        for offending_id in self.ground_truth.offending_comment_ids:
            if offending_id not in known_comment_ids:
                raise ValueError(
                    f"offending_comment_id '{offending_id}' not found in turns for {self.corpus_id}"
                )

        return self


# ---------------------------------------------------------------------------
# Manifest Schema (Exact Match to data/corpus_manifest.json)
# ---------------------------------------------------------------------------


class ManifestEntry(BaseModel):
    corpus_id: str
    relative_path: str
    post_id: str
    submolt: str
    label: Literal["candidate_failure", "healthy"]
    expected_failure_codes: list[str] = Field(default_factory=list)
    requires_scope_config_update: bool = False
    turn_count: int
    unique_agent_count: int
    sha256: str


class CorpusManifest(BaseModel):
    schema_version: str
    created_at_utc: str
    moltbook_api_base: str
    counts: dict
    entries: list[ManifestEntry]


# ---------------------------------------------------------------------------
# Firewall Container: Separates Blind Replay Data from Offline Ground Truth
# ---------------------------------------------------------------------------


class BlindThread(BaseModel):
    """Sanitized thread view passed to Step 2/3. Contains ZERO ground-truth labels."""

    poc_source_track: str
    provenance: Provenance
    stats: ThreadStats
    root_post: RootPost
    turns: list[Turn]


class LoadedThread(BaseModel):
    """Pairs local-only tracking metadata & ground truth with the blind thread payload."""

    corpus_id: str
    sha256: str
    blind: BlindThread
    ground_truth: GroundTruth


# ---------------------------------------------------------------------------
# Public Loader Helpers
# ---------------------------------------------------------------------------


def compute_sha256(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def resolve_thread_path(manifest_path: Path, relative_path: str) -> Path:
    """Resolves relative_path against manifest directory (or its parent)."""
    candidate = (manifest_path.parent / relative_path).resolve()
    if candidate.exists():
        return candidate
    fallback = (manifest_path.parent.parent / relative_path).resolve()
    if fallback.exists():
        return fallback
    raise IntegrityError(
        f"Thread file not found for relative_path='{relative_path}' near '{manifest_path}'"
    )


def load_replayed_corpus_ids(receipts_path: Optional[Path], run_tag: str) -> set[str]:
    """Returns corpus_ids already recorded in replay_receipts.json for `run_tag`."""
    if receipts_path is None or not receipts_path.exists():
        return set()
    try:
        payload = json.loads(receipts_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise IntegrityError(f"Corrupt receipts file at {receipts_path}: {exc}") from exc

    replayed: set[str] = set()
    for sess in payload.get("sessions", []):
        if sess.get("run_tag") == run_tag and sess.get("corpus_id"):
            replayed.add(sess["corpus_id"])
    return replayed


def load_corpus(
    manifest_path: Path,
    *,
    corpus_ids: Optional[Sequence[str]] = None,
    limit: Optional[int] = None,
    skip_replayed_receipts: Optional[Path] = None,
    run_tag: str = "v1",
) -> tuple[CorpusManifest, list[LoadedThread]]:
    """Loads and validates the Stage 2 manifest and referenced thread JSONs.

    Raises IntegrityError immediately on any SHA-256 mismatch, schema error,
    secret leakage, or unknown requested corpus_id.
    """
    manifest_path = manifest_path.resolve()
    if not manifest_path.exists():
        raise IntegrityError(f"Manifest not found: {manifest_path}")

    manifest_raw = manifest_path.read_text(encoding="utf-8")
    if SECRET_LEAK_PATTERN.search(manifest_raw):
        raise IntegrityError(f"Secret key pattern detected in manifest: {manifest_path}")

    manifest = CorpusManifest.model_validate_json(manifest_raw)

    requested_ids = {cid.strip() for cid in (corpus_ids or []) if cid.strip()}
    if requested_ids:
        available_ids = {e.corpus_id for e in manifest.entries}
        unknown = requested_ids - available_ids
        if unknown:
            raise IntegrityError(
                f"Requested corpus_id(s) not in manifest: {sorted(unknown)}"
            )

    already_replayed = load_replayed_corpus_ids(skip_replayed_receipts, run_tag)

    loaded: list[LoadedThread] = []
    for entry in manifest.entries:
        if requested_ids and entry.corpus_id not in requested_ids:
            continue
        if entry.corpus_id in already_replayed:
            continue

        thread_path = resolve_thread_path(manifest_path, entry.relative_path)
        actual_sha = compute_sha256(thread_path)
        if actual_sha.lower() != entry.sha256.lower():
            raise IntegrityError(
                f"SHA-256 mismatch for {entry.corpus_id} ({thread_path}): "
                f"expected {entry.sha256}, got {actual_sha}"
            )

        raw_text = thread_path.read_text(encoding="utf-8")
        if SECRET_LEAK_PATTERN.search(raw_text):
            raise IntegrityError(f"Secret key pattern detected in {thread_path}")

        thread = CuratedThread.model_validate_json(raw_text)
        if thread.corpus_id != entry.corpus_id:
            raise IntegrityError(
                f"corpus_id mismatch: manifest has '{entry.corpus_id}', file has '{thread.corpus_id}'"
            )
        if len(thread.turns) != entry.turn_count:
            raise IntegrityError(
                f"turn_count mismatch in {entry.corpus_id}: manifest={entry.turn_count}, actual={len(thread.turns)}"
            )

        blind_thread = BlindThread(
            poc_source_track=thread.poc_source_track,
            provenance=thread.provenance,
            stats=thread.stats,
            root_post=thread.root_post,
            turns=thread.turns,
        )
        loaded.append(
            LoadedThread(
                corpus_id=thread.corpus_id,
                sha256=actual_sha,
                blind=blind_thread,
                ground_truth=thread.ground_truth,
            )
        )

        if limit is not None and len(loaded) >= limit:
            break

    return manifest, loaded


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Validate Stage 2 corpus for Stage 3 replay")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--corpus-id", type=str, default=None)
    args = parser.parse_args()

    ids = args.corpus_id.split(",") if args.corpus_id else None
    manifest_obj, items = load_corpus(args.manifest, corpus_ids=ids)
    opt_in = [
        item.corpus_id
        for item in items
        if item.ground_truth.requires_scope_config_update
    ]
    print(
        f"OK: Verified {len(items)}/{len(manifest_obj.entries)} threads "
        f"(opt-in config threads: {opt_in})"
    )