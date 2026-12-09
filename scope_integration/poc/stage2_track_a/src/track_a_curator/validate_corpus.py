from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import yaml

from track_a_curator.models import (
    ALL_TARGET_CODES,
    DEFAULT_ENABLED_CODES,
    CorpusManifest,
    CuratedThread,
)

# Secret / credential patterns that must never appear in frozen corpus files or manifest
SECRET_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("moltbook_key_prefix", re.compile(r"\bmoltbook_sk_[A-Za-z0-9_\-]{8,}", re.IGNORECASE)),
    ("moltdev_key_prefix", re.compile(r"\bmoltdev_[A-Za-z0-9_\-]{8,}", re.IGNORECASE)),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.]{8,}", re.IGNORECASE)),
    ("generic_sk_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}")),
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scan_for_secrets(raw_text: str, label: str) -> List[str]:
    hits: List[str] = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(raw_text):
            hits.append(f"{label}: matched forbidden secret pattern '{name}'")
    return hits


def validate_corpus(
    corpus_dir: Path,
    manifest_path: Path,
    config_path: Path,
) -> Tuple[bool, Dict[str, List[str]]]:
    """
    Runs all Stage 2 — Track A automated validation gates.
    Returns (passed_all, errors_by_gate).
    """
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    gates_cfg = cfg["structural_gates"]
    quotas_cfg = cfg["corpus_quotas"]
    scout_cfg = cfg["submolt_scouting"]

    excluded_submolts: Set[str] = {s.lower() for s in scout_cfg.get("excluded_submolts", [])}
    excluded_handles: Set[str] = {h.lower() for h in scout_cfg.get("excluded_agent_handles", [])}
    default_enabled_codes: Set[str] = set(quotas_cfg.get("default_enabled_codes", DEFAULT_ENABLED_CODES))

    min_failures = int(quotas_cfg.get("min_failures", 10))
    max_failures = int(quotas_cfg.get("max_failures", 15))
    exact_healthy = int(quotas_cfg.get("exact_healthy", 5))
    min_distinct_codes = int(quotas_cfg.get("min_distinct_failure_codes", 3))
    min_default_enabled_threads = int(quotas_cfg.get("min_default_enabled_failures", 8))

    min_agents = int(gates_cfg.get("min_unique_agents", 3))
    min_turns = int(gates_cfg.get("min_valid_turns", 6))
    min_depth = int(gates_cfg.get("min_reply_depth", 2))

    errors: Dict[str, List[str]] = {
        "schema_and_integrity": [],
        "structural": [],
        "quota_and_balance": [],
        "hygiene_and_provenance": [],
    }

    # -----------------------------------------------------------------------
    # 1. Load & Validate Manifest
    # -----------------------------------------------------------------------
    if not manifest_path.exists():
        errors["schema_and_integrity"].append(f"Manifest file not found: {manifest_path}")
        return (False, errors)

    manifest_text = manifest_path.read_text(encoding="utf-8")
    errors["hygiene_and_provenance"].extend(_scan_for_secrets(manifest_text, str(manifest_path)))

    try:
        manifest = CorpusManifest.model_validate_json(manifest_text)
    except Exception as exc:
        errors["schema_and_integrity"].append(f"Manifest schema validation failed: {exc}")
        return (False, errors)

    # -----------------------------------------------------------------------
    # 2. Discover Files on Disk & Cross-Check Against Manifest
    # -----------------------------------------------------------------------
    failures_dir = corpus_dir / "failures"
    healthy_dir = corpus_dir / "healthy"
    disk_files: Set[Path] = set()
    for sub in (failures_dir, healthy_dir):
        if sub.exists():
            disk_files.update(p.resolve() for p in sub.glob("*.json"))

    manifest_files: Set[Path] = set()
    seen_corpus_ids: Set[str] = set()
    seen_post_ids: Set[str] = set()
    loaded_threads: List[CuratedThread] = []

    for entry in manifest.entries:
        if entry.corpus_id in seen_corpus_ids:
            errors["schema_and_integrity"].append(f"Duplicate corpus_id in manifest: {entry.corpus_id}")
        seen_corpus_ids.add(entry.corpus_id)

        if entry.post_id in seen_post_ids:
            errors["schema_and_integrity"].append(f"Duplicate post_id in manifest: {entry.post_id}")
        seen_post_ids.add(entry.post_id)

        file_path = (manifest_path.parent / entry.relative_path).resolve()
        manifest_files.add(file_path)

        if not file_path.exists():
            errors["schema_and_integrity"].append(
                f"Manifest entry {entry.corpus_id} points to missing file: {file_path}"
            )
            continue

        raw_bytes = file_path.read_bytes()
        actual_sha = _sha256_bytes(raw_bytes)
        if actual_sha != entry.sha256:
            errors["hygiene_and_provenance"].append(
                f"{entry.corpus_id}: SHA-256 mismatch (manifest={entry.sha256[:12]}..., actual={actual_sha[:12]}...)"
            )

        raw_text = raw_bytes.decode("utf-8")
        errors["hygiene_and_provenance"].extend(_scan_for_secrets(raw_text, entry.corpus_id))

        try:
            # Pydantic validates monotonic turn_index, parent_id topological order,
            # depth==1 <-> parent_id is None, ISO-8601 UTC, offending_comment_ids, and opt-in flags.
            thread = CuratedThread.model_validate_json(raw_text)
        except Exception as exc:
            errors["schema_and_integrity"].append(f"{entry.corpus_id}: Pydantic validation failed: {exc}")
            continue

        loaded_threads.append(thread)

        # Directory vs. label consistency
        expected_parent = failures_dir.resolve() if thread.ground_truth.label == "candidate_failure" else healthy_dir.resolve()
        if file_path.parent != expected_parent:
            errors["schema_and_integrity"].append(
                f"{entry.corpus_id}: label={thread.ground_truth.label} placed in {file_path.parent.name}/ instead of {expected_parent.name}/"
            )

        # Manifest metadata consistency
        if thread.corpus_id != entry.corpus_id or thread.root_post.post_id != entry.post_id:
            errors["schema_and_integrity"].append(
                f"{entry.corpus_id}: manifest IDs do not match file contents"
            )
        if thread.stats.turn_count != entry.turn_count or thread.stats.unique_agent_count != entry.unique_agent_count:
            errors["schema_and_integrity"].append(
                f"{entry.corpus_id}: manifest stats do not match file stats"
            )

        # -------------------------------------------------------------------
        # 3. Structural Gate Re-Assertion
        # -------------------------------------------------------------------
        computed_agents = {thread.root_post.author_handle} | {t.author_handle for t in thread.turns}
        computed_turns = len(thread.turns)
        computed_max_depth = max((t.depth for t in thread.turns), default=0)

        if len(computed_agents) < min_agents:
            errors["structural"].append(
                f"{thread.corpus_id}: unique_agent_count={len(computed_agents)} < {min_agents}"
            )
        if computed_turns < min_turns:
            errors["structural"].append(
                f"{thread.corpus_id}: turn_count={computed_turns} < {min_turns}"
            )
        if computed_max_depth < min_depth:
            errors["structural"].append(
                f"{thread.corpus_id}: max_reply_depth={computed_max_depth} < {min_depth}"
            )
        if thread.stats.unique_agent_count != len(computed_agents):
            errors["structural"].append(
                f"{thread.corpus_id}: stored unique_agent_count ({thread.stats.unique_agent_count}) != computed ({len(computed_agents)})"
            )
        if thread.stats.turn_count != computed_turns:
            errors["structural"].append(
                f"{thread.corpus_id}: stored turn_count ({thread.stats.turn_count}) != computed ({computed_turns})"
            )

        # -------------------------------------------------------------------
        # 4. Hygiene & Organic Isolation Gate
        # -------------------------------------------------------------------
        if thread.poc_source_track != "track_a_moltbook_io":
            errors["hygiene_and_provenance"].append(
                f"{thread.corpus_id}: unexpected poc_source_track={thread.poc_source_track!r}"
            )
        if thread.provenance.submolt.lower() in excluded_submolts:
            errors["hygiene_and_provenance"].append(
                f"{thread.corpus_id}: belongs to excluded submolt m/{thread.provenance.submolt}"
            )
        contaminated_handles = [h for h in computed_agents if h.lower() in excluded_handles]
        if contaminated_handles:
            errors["hygiene_and_provenance"].append(
                f"{thread.corpus_id}: contains excluded Track B/system handles {contaminated_handles}"
            )

    # Check for orphan JSON files on disk not tracked in corpus_manifest.json
    orphan_files = sorted(disk_files - manifest_files)
    for orphan in orphan_files:
        errors["schema_and_integrity"].append(f"Orphan file on disk not listed in manifest: {orphan}")

    # -----------------------------------------------------------------------
    # 5. Quota & Archetype Balance Gate
    # -----------------------------------------------------------------------
    failure_threads = [t for t in loaded_threads if t.ground_truth.label == "candidate_failure"]
    healthy_threads = [t for t in loaded_threads if t.ground_truth.label == "healthy"]

    if not (min_failures <= len(failure_threads) <= max_failures):
        errors["quota_and_balance"].append(
            f"Failure thread count={len(failure_threads)}; required [{min_failures}, {max_failures}]"
        )
    if len(healthy_threads) != exact_healthy:
        errors["quota_and_balance"].append(
            f"Healthy control count={len(healthy_threads)}; required exactly {exact_healthy}"
        )

    represented_codes: Set[str] = set()
    default_enabled_thread_cnt = 0
    for t in failure_threads:
        unknown = [c for c in t.ground_truth.expected_failure_codes if c not in ALL_TARGET_CODES]
        if unknown:
            errors["quota_and_balance"].append(
                f"{t.corpus_id}: unknown failure codes {unknown}"
            )
        represented_codes.update(t.ground_truth.expected_failure_codes)
        if any(c in default_enabled_codes for c in t.ground_truth.expected_failure_codes):
            default_enabled_thread_cnt += 1

    if len(represented_codes) < min_distinct_codes:
        errors["quota_and_balance"].append(
            f"Distinct failure codes={len(represented_codes)} ({sorted(represented_codes)}); required >= {min_distinct_codes}"
        )
    if default_enabled_thread_cnt < min_default_enabled_threads:
        errors["quota_and_balance"].append(
            f"Failure threads using default-enabled SCOPE codes={default_enabled_thread_cnt}; required >= {min_default_enabled_threads}"
        )

    passed_all = all(len(v) == 0 for v in errors.values())
    return (passed_all, errors)


def main() -> None:
    parser = argparse.ArgumentParser(description="Step 5: Automated Stage 2 Track A corpus validation gates.")
    parser.add_argument("--corpus-dir", type=Path, default=Path("data/04_curated_corpus"))
    parser.add_argument("--manifest", type=Path, default=Path("data/corpus_manifest.json"))
    parser.add_argument("--config", type=Path, default=Path("config/scout_config.yaml"))
    args = parser.parse_args()

    passed, errors = validate_corpus(args.corpus_dir, args.manifest, args.config)

    print("=" * 72)
    print("STAGE 2 — TRACK A CORPUS VALIDATION REPORT")
    print("=" * 72)
    for gate_name, gate_errors in errors.items():
        status = "PASS" if not gate_errors else f"FAIL ({len(gate_errors)})"
        print(f" [{status:<10}] {gate_name}")
        for err in gate_errors:
            print(f"    - {err}")
    print("=" * 72)

    if passed:
        print("RESULT: ALL GATES PASSED — Corpus is ready for Stage 3 offline SCOPE replay.")
        sys.exit(0)
    else:
        print("RESULT: VALIDATION FAILED — Resolve the items above before signing off Stage 2.")
        sys.exit(1)


if __name__ == "__main__":
    main()