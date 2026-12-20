from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_ENABLED_CODES = {"CE-1", "CC-3", "DC-3", "DE-1", "DR-2"}
OPT_IN_CODES = {"CR-1", "CS-1"}
ALL_TARGET_CODES = DEFAULT_ENABLED_CODES | OPT_IN_CODES


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Live Moltbook API Models (verified against Step 0 posts.json & detailed_post.json)
# ---------------------------------------------------------------------------
class RawAuthor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    name: str
    karma: Optional[int] = None


class RawPost(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    title: str = ""
    content: str = ""
    url: Optional[str] = None
    author: RawAuthor
    submolt_name: Optional[str] = None
    upvotes: int = 0
    downvotes: int = 0
    comment_count: int = 0
    is_pinned: bool = False
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def normalize_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class RawComment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    post_id: str
    parent_id: Optional[str] = None  # Omitted by Moltbook API at depth == 0
    content: str = ""
    author_id: Optional[str] = None
    author: RawAuthor
    upvotes: int = 0
    downvotes: int = 0
    score: int = 0
    reply_count: int = 0
    is_deleted: bool = False
    depth: int = 0  # Moltbook API is 0-indexed (0 = reply to root post)
    verification_status: Optional[str] = None  # "verified" | "pending" | "failed"
    is_spam: bool = False
    created_at: datetime
    updated_at: Optional[datetime] = None
    replies: List[RawComment] = Field(default_factory=list)

    @field_validator("created_at")
    @classmethod
    def normalize_created_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


RawComment.model_rebuild()


# ---------------------------------------------------------------------------
# Canonical Track A Corpus Models (Stage 2 -> Stage 3 offline contract)
# ---------------------------------------------------------------------------
class Provenance(BaseModel):
    submolt: str
    post_id: str
    post_url: str
    segmentation_mode: Literal["full_thread", "atm_topic_cluster", "subtree_slice"] = "full_thread"
    atm_cluster_id: Optional[str] = None
    atm_topic_label: Optional[str] = None


class ThreadStats(BaseModel):
    unique_agent_count: int = Field(ge=1)
    turn_count: int = Field(ge=1)
    max_reply_depth: int = Field(ge=1)
    idle_hours_at_harvest: float = Field(ge=0.0)
    pruned_leaf_noise_count: int = Field(default=0, ge=0)


class RootPost(BaseModel):
    post_id: str
    author_handle: str
    created_at_utc: datetime
    title: str
    content: str

    @field_validator("created_at_utc")
    @classmethod
    def normalize_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class ThreadTurn(BaseModel):
    turn_index: int = Field(ge=1)
    comment_id: str
    parent_id: Optional[str] = None  # Strictly None iff depth == 1 (reply to root_post)
    reply_to_author: str
    depth: int = Field(ge=1)         # Canonical 1-indexed depth (API depth + 1)
    author_handle: str
    created_at_utc: datetime
    content: str
    verification_status: Optional[str] = None
    is_noise_retained: bool = False  # True only if non-leaf spam/deleted node was retained to preserve topology
    extracted_mentions: List[str] = Field(default_factory=list)
    extracted_urls: List[str] = Field(default_factory=list)

    @field_validator("created_at_utc")
    @classmethod
    def normalize_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @model_validator(mode="after")
    def validate_depth_parent_consistency(self) -> "ThreadTurn":
        if self.depth == 1 and self.parent_id is not None:
            raise ValueError(f"Turn {self.comment_id}: depth == 1 must have parent_id=None")
        if self.depth > 1 and not self.parent_id:
            raise ValueError(f"Turn {self.comment_id}: depth == {self.depth} requires non-null parent_id")
        return self


class GroundTruth(BaseModel):
    label: Literal["candidate_failure", "healthy"]
    expected_failure_codes: List[str] = Field(default_factory=list)
    requires_scope_config_update: bool = False
    offending_comment_ids: List[str] = Field(default_factory=list)
    evidence_summary: str = Field(min_length=10)
    reviewed_by: str
    reviewed_at_utc: datetime

    @field_validator("reviewed_at_utc")
    @classmethod
    def normalize_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @model_validator(mode="after")
    def validate_label_and_codes(self) -> "GroundTruth":
        if self.label == "healthy":
            if self.expected_failure_codes:
                raise ValueError("Healthy control threads must have empty expected_failure_codes")
        else:
            if not self.expected_failure_codes:
                raise ValueError("Failure threads must specify at least one expected_failure_code")
            if any(c in OPT_IN_CODES for c in self.expected_failure_codes) and not self.requires_scope_config_update:
                raise ValueError(
                    "Threads expecting opt-in codes (CR-1/CS-1) must set requires_scope_config_update=True"
                )
        return self


class HarvestedThread(BaseModel):
    """Output of Step 2 (harvest_threads.py) prior to human curation."""

    schema_version: str = "1.0.0"
    poc_source_track: Literal["track_a_moltbook_io"] = "track_a_moltbook_io"
    harvested_at_utc: datetime
    provenance: Provenance
    stats: ThreadStats
    root_post: RootPost
    turns: List[ThreadTurn]

    @field_validator("harvested_at_utc")
    @classmethod
    def normalize_utc(cls, v: datetime) -> datetime:
        return _ensure_utc(v)

    @model_validator(mode="after")
    def validate_tree_integrity(self) -> "HarvestedThread":
        seen_ids: set[str] = set()
        for expected_idx, turn in enumerate(self.turns, start=1):
            if turn.turn_index != expected_idx:
                raise ValueError(
                    f"turn_index must be strictly monotonic 1..N; got {turn.turn_index} at position {expected_idx}"
                )
            if turn.comment_id in seen_ids:
                raise ValueError(f"Duplicate comment_id detected: {turn.comment_id}")
            if turn.parent_id is not None and turn.parent_id not in seen_ids:
                raise ValueError(
                    f"Topological violation on turn {turn.comment_id}: parent_id {turn.parent_id} "
                    "not found in preceding turns"
                )
            seen_ids.add(turn.comment_id)
        return self


class CuratedThread(HarvestedThread):
    """Frozen Stage 2 deliverable (data/04_curated_corpus/{failures|healthy}/<corpus_id>.json)."""

    corpus_id: str = Field(pattern=r"^ta_(fail|healthy)_\d{3}$")
    ground_truth: GroundTruth

    @model_validator(mode="after")
    def validate_offending_ids_exist(self) -> "CuratedThread":
        valid_ids = {self.root_post.post_id} | {t.comment_id for t in self.turns}
        missing = [cid for cid in self.ground_truth.offending_comment_ids if cid not in valid_ids]
        if missing:
            raise ValueError(f"offending_comment_ids not present in thread: {missing}")
        return self


# ---------------------------------------------------------------------------
# Triage & Manifest Models
# ---------------------------------------------------------------------------
class TriageResult(BaseModel):
    post_id: str
    submolt: str
    harvested_path: str
    lexical_score: float
    lexical_signals: Dict[str, int]
    triage_bucket: Literal["candidate_failure", "candidate_healthy", "reject"]
    suspected_codes: List[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"]
    suspected_comment_ids: List[str] = Field(default_factory=list)
    brief_rationale: str


class ManifestEntry(BaseModel):
    corpus_id: str
    relative_path: str
    post_id: str
    submolt: str
    label: Literal["candidate_failure", "healthy"]
    expected_failure_codes: List[str]
    requires_scope_config_update: bool
    turn_count: int
    unique_agent_count: int
    sha256: str


class CorpusManifest(BaseModel):
    schema_version: str = "1.0.0"
    created_at_utc: datetime
    moltbook_api_base: str = "https://www.moltbook.com/api/v1"
    counts: Dict[str, object]
    entries: List[ManifestEntry]