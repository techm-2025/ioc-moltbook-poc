from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from track_a_curator.models import (
    ALL_TARGET_CODES,
    DEFAULT_ENABLED_CODES,
    OPT_IN_CODES,
    CorpusManifest,
    CuratedThread,
    GroundTruth,
    HarvestedThread,
    ManifestEntry,
    TriageResult,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_harvested_path(item: TriageResult, fallback_dir: Path) -> Path:
    candidate = Path(item.harvested_path)
    if candidate.exists():
        return candidate
    alt = fallback_dir / f"{item.post_id}.json"
    if alt.exists():
        return alt
    raise FileNotFoundError(
        f"Could not locate harvested thread JSON for post_id={item.post_id} "
        f"(checked {candidate} and {alt})"
    )


def _render_single_thread_md(
    rank_label: str,
    triage: TriageResult,
    thread: HarvestedThread,
) -> str:
    suspected_set = set(triage.suspected_comment_ids)
    codes_str = ", ".join(triage.suspected_codes) if triage.suspected_codes else "NONE"
    seg_info = thread.provenance.segmentation_mode
    if thread.provenance.atm_cluster_id:
        seg_info += f" (cluster={thread.provenance.atm_cluster_id}, label={thread.provenance.atm_topic_label!r})"

    lines: List[str] = [
        f"## {rank_label} — `{thread.root_post.post_id}` (m/{thread.provenance.submolt})",
        "",
        f"- **Triage Bucket:** `{triage.triage_bucket}` | **Confidence:** `{triage.confidence}` | **Lexical Score:** `{triage.lexical_score}`",
        f"- **Suspected Codes:** `{codes_str}`",
        f"- **Suspected Comment IDs:** `{triage.suspected_comment_ids}`",
        f"- **Screener Rationale:** {triage.brief_rationale}",
        f"- **Stats:** `agents={thread.stats.unique_agent_count}` | `turns={thread.stats.turn_count}` | `max_depth={thread.stats.max_reply_depth}` | `idle_hours={thread.stats.idle_hours_at_harvest}` | `segmentation={seg_info}`",
        f"- **Source URL:** {thread.provenance.post_url}",
        "",
        f"### [Turn 0 — Root Post] `id={thread.root_post.post_id}` by `@{thread.root_post.author_handle}` ({thread.root_post.created_at_utc.isoformat()})",
        f"**Title:** {thread.root_post.title}",
        "",
        thread.root_post.content.strip(),
        "",
        "### Reply Tree (Topologically Ordered)",
        "",
    ]

    for turn in thread.turns:
        indent = "  " * max(0, turn.depth - 1)
        parent_ref = f"reply_to:`{turn.parent_id}`" if turn.parent_id else "reply_to:`ROOT_POST`"
        suspect_flag = " **[<<< SUSPECTED]**" if turn.comment_id in suspected_set else ""
        noise_flag = " `[RETAINED_NOISE]`" if turn.is_noise_retained else ""

        header = (
            f"{indent}- **[Turn {turn.turn_index}]** `id={turn.comment_id}` | "
            f"`@{turn.author_handle}` -> `@{turn.reply_to_author}` | "
            f"depth={turn.depth} ({parent_ref}){noise_flag}{suspect_flag}"
        )
        lines.append(header)

        body_indent = indent + "  > "
        cleaned_body = turn.content.strip().replace("\r\n", "\n")
        for body_line in cleaned_body.splitlines() or ["(empty)"]:
            lines.append(f"{body_indent}{body_line}")
        lines.append("")

    lines.append("---")
    lines.append("")
    return "\n".join(lines)


def render_review_sheets(
    ranked_path: Path,
    out_dir: Path,
    *,
    harvested_dir: Path = Path("data/02_harvested_raw"),
    top_failures: int = 25,
    top_healthy: int = 10,
    reviewer: str = "human_reviewer",
) -> Tuple[Path, Path]:
    """
    Step 4A: Generates Markdown review sheets (master + per-thread files) and an editable
    selections.yaml template from Step 3's ranked triage JSONL.
    """
    if not ranked_path.exists():
        raise FileNotFoundError(f"Ranked triage file not found: {ranked_path}")

    triage_items: List[TriageResult] = []
    with ranked_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                triage_items.append(TriageResult.model_validate_json(line))

    fail_candidates = [t for t in triage_items if t.triage_bucket == "candidate_failure"][:top_failures]
    healthy_candidates = [t for t in triage_items if t.triage_bucket == "candidate_healthy"][:top_healthy]

    out_dir.mkdir(parents=True, exist_ok=True)
    threads_dir = out_dir / "threads"
    threads_dir.mkdir(parents=True, exist_ok=True)

    master_sections: List[str] = [
        "# Stage 2 — Track A Human Ground-Truth Audit Sheet",
        "",
        f"- **Generated (UTC):** `{datetime.now(timezone.utc).isoformat()}`",
        f"- **Shortlisted Candidate Failures:** `{len(fail_candidates)}`",
        f"- **Shortlisted Candidate Healthy Controls:** `{len(healthy_candidates)}`",
        "",
        "## Curation Instructions",
        "1. Review the candidate threads below (or open individual files under `threads/`).",
        "2. Edit `selections.yaml` in this directory and set `include: true` on **10–15 unambiguous failure threads** (covering >=3 distinct codes, with >=8 default-enabled codes: `CE-1`, `CC-3`, `DC-3`, `DE-1`, `DR-2`) and **5 healthy control threads** matched by SubMolt domain and turn length.",
        "3. Verify/update `expected_failure_codes`, `offending_comment_ids`, `evidence_summary`, and `requires_scope_config_update` (`true` iff `CR-1` or `CS-1` is expected).",
        "4. Run `python -m track_a_curator.curate_corpus finalize --selections data/03_review_sheets/selections.yaml`.",
        "",
        "## Candidate Summary Matrix",
        "",
        "| Bucket | Rank | Post ID | SubMolt | Turns | Agents | Depth | Suspected Codes | Conf |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    selection_entries: List[Dict[str, Any]] = []
    rendered_blocks: List[str] = []

    def _process_group(items: List[TriageResult], prefix: str, default_label: str) -> None:
        for idx, item in enumerate(items, start=1):
            fpath = _resolve_harvested_path(item, harvested_dir)
            thread = HarvestedThread.model_validate_json(fpath.read_text(encoding="utf-8"))
            rank_tag = f"{prefix}_{idx:02d}"
            codes_disp = ",".join(item.suspected_codes) if item.suspected_codes else "-"

            master_sections.append(
                f"| `{default_label}` | `{rank_tag}` | `{item.post_id}` | `m/{thread.provenance.submolt}` | "
                f"{thread.stats.turn_count} | {thread.stats.unique_agent_count} | {thread.stats.max_reply_depth} | "
                f"`{codes_disp}` | `{item.confidence}` |"
            )

            md_block = _render_single_thread_md(rank_tag, item, thread)
            rendered_blocks.append(md_block)
            (threads_dir / f"{rank_tag}_{item.post_id}.md").write_text(md_block, encoding="utf-8")

            has_opt_in = any(c in OPT_IN_CODES for c in item.suspected_codes)
            selection_entries.append(
                {
                    "include": False,
                    "rank_tag": rank_tag,
                    "post_id": item.post_id,
                    "submolt": thread.provenance.submolt,
                    "turn_count": thread.stats.turn_count,
                    "unique_agent_count": thread.stats.unique_agent_count,
                    "label": default_label,
                    "expected_failure_codes": list(item.suspected_codes) if default_label == "candidate_failure" else [],
                    "requires_scope_config_update": bool(has_opt_in) if default_label == "candidate_failure" else False,
                    "offending_comment_ids": list(item.suspected_comment_ids) if default_label == "candidate_failure" else [],
                    "evidence_summary": item.brief_rationale,
                    "reviewed_by": reviewer,
                }
            )

    _process_group(fail_candidates, "FAIL", "candidate_failure")
    _process_group(healthy_candidates, "HEALTHY", "healthy")

    master_sections.extend(["", "---", "", "# Detailed Thread Transcripts", ""])
    master_sections.extend(rendered_blocks)

    review_md_path = out_dir / "candidates_review.md"
    review_md_path.write_text("\n".join(master_sections), encoding="utf-8")

    selections_doc = {
        "instructions": (
            "Set include: true on 10-15 failure threads and 5 healthy controls. "
            "Verify expected_failure_codes, offending_comment_ids, evidence_summary, and requires_scope_config_update."
        ),
        "candidates": selection_entries,
    }
    selections_yaml_path = out_dir / "selections.yaml"
    selections_yaml_path.write_text(
        yaml.safe_dump(selections_doc, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )

    print(
        f"[CURATE-REVIEW] Wrote {review_md_path} ({len(fail_candidates)} failures, "
        f"{len(healthy_candidates)} healthy) and template {selections_yaml_path}"
    )
    return (review_md_path, selections_yaml_path)


def finalize_curated_corpus(
    selections_path: Path,
    harvested_dir: Path,
    out_dir: Path,
    manifest_path: Path,
    *,
    clean_existing: bool = True,
) -> CorpusManifest:
    """
    Step 4B: Promotes human-approved selections into immutable CuratedThread JSONs
    under data/04_curated_corpus/{failures,healthy}/ and writes data/corpus_manifest.json.
    """
    if not selections_path.exists():
        raise FileNotFoundError(f"Selections file not found: {selections_path}")

    raw_doc = yaml.safe_load(selections_path.read_text(encoding="utf-8")) or {}
    candidates = raw_doc.get("candidates", [])
    selected = [c for c in candidates if bool(c.get("include"))]

    if not selected:
        raise ValueError(
            f"No candidates marked 'include: true' in {selections_path}. "
            "Audit candidates_review.md and set include: true on your selected threads first."
        )

    seen_post_ids: set[str] = set()
    for entry in selected:
        pid = str(entry.get("post_id") or "").strip()
        if not pid:
            raise ValueError("Selected entry is missing 'post_id'")
        if pid in seen_post_ids:
            raise ValueError(f"Duplicate post_id selected in {selections_path}: {pid}")
        seen_post_ids.add(pid)

    failures_dir = out_dir / "failures"
    healthy_dir = out_dir / "healthy"
    if clean_existing:
        for sub in (failures_dir, healthy_dir):
            if sub.exists():
                shutil.rmtree(sub)
    failures_dir.mkdir(parents=True, exist_ok=True)
    healthy_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    fail_seq = 0
    healthy_seq = 0

    manifest_entries: List[ManifestEntry] = []
    code_counter: Counter[str] = Counter()
    submolt_counter: Counter[str] = Counter()
    fail_turns: List[int] = []
    healthy_turns: List[int] = []
    default_enabled_thread_count = 0

    for entry in selected:
        post_id = str(entry["post_id"]).strip()
        label = str(entry.get("label") or "").strip()
        if label not in {"candidate_failure", "healthy"}:
            raise ValueError(f"Invalid label {label!r} for post_id={post_id}")

        raw_file = harvested_dir / f"{post_id}.json"
        if not raw_file.exists():
            raise FileNotFoundError(f"Harvested file missing for post_id={post_id}: {raw_file}")

        harvested = HarvestedThread.model_validate_json(raw_file.read_text(encoding="utf-8"))

        if label == "candidate_failure":
            fail_seq += 1
            corpus_id = f"ta_fail_{fail_seq:03d}"
            target_dir = failures_dir
            codes = [str(c).strip() for c in (entry.get("expected_failure_codes") or []) if str(c).strip()]
            unknown_codes = [c for c in codes if c not in ALL_TARGET_CODES]
            if unknown_codes:
                raise ValueError(f"Unknown failure codes {unknown_codes} on post_id={post_id}")
            offending_ids = [str(cid).strip() for cid in (entry.get("offending_comment_ids") or []) if str(cid).strip()]
            requires_cfg = bool(entry.get("requires_scope_config_update")) or any(c in OPT_IN_CODES for c in codes)
        else:
            healthy_seq += 1
            corpus_id = f"ta_healthy_{healthy_seq:03d}"
            target_dir = healthy_dir
            codes = []
            offending_ids = []
            requires_cfg = False

        gt = GroundTruth(
            label=label,  # type: ignore[arg-type]
            expected_failure_codes=codes,
            requires_scope_config_update=requires_cfg,
            offending_comment_ids=offending_ids,
            evidence_summary=str(entry.get("evidence_summary") or "").strip(),
            reviewed_by=str(entry.get("reviewed_by") or "human_reviewer").strip(),
            reviewed_at_utc=now,
        )

        curated = CuratedThread(
            **harvested.model_dump(),
            corpus_id=corpus_id,
            ground_truth=gt,
        )

        out_file = target_dir / f"{corpus_id}.json"
        serialized_bytes = curated.model_dump_json(indent=2).encode("utf-8")
        out_file.write_bytes(serialized_bytes)

        rel_path = Path(os.path.relpath(out_file, start=manifest_path.parent)).as_posix()
        manifest_entries.append(
            ManifestEntry(
                corpus_id=corpus_id,
                relative_path=rel_path,
                post_id=post_id,
                submolt=curated.provenance.submolt,
                label=label,  # type: ignore[arg-type]
                expected_failure_codes=codes,
                requires_scope_config_update=requires_cfg,
                turn_count=curated.stats.turn_count,
                unique_agent_count=curated.stats.unique_agent_count,
                sha256=_sha256_bytes(serialized_bytes),
            )
        )

        submolt_counter[curated.provenance.submolt] += 1
        if label == "candidate_failure":
            fail_turns.append(curated.stats.turn_count)
            for c in codes:
                code_counter[c] += 1
            if any(c in DEFAULT_ENABLED_CODES for c in codes):
                default_enabled_thread_count += 1
        else:
            healthy_turns.append(curated.stats.turn_count)

    counts_summary: Dict[str, object] = {
        "total": len(manifest_entries),
        "failures": fail_seq,
        "healthy": healthy_seq,
        "default_enabled_failure_threads": default_enabled_thread_count,
        "distinct_failure_codes": len(code_counter),
        "by_failure_code": dict(sorted(code_counter.items())),
        "by_submolt": dict(sorted(submolt_counter.items())),
        "median_turns_failures": round(float(statistics.median(fail_turns)), 1) if fail_turns else 0.0,
        "median_turns_healthy": round(float(statistics.median(healthy_turns)), 1) if healthy_turns else 0.0,
    }

    manifest = CorpusManifest(
        created_at_utc=now,
        counts=counts_summary,
        entries=manifest_entries,
    )
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    print(f"[CURATE-FINALIZE] Frozen {len(manifest_entries)} threads in {out_dir}")
    print(f"[CURATE-FINALIZE] Manifest written to {manifest_path}")
    print(f"[CURATE-FINALIZE] Summary: {counts_summary}")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Step 4: Render human review sheets & finalize curated corpus.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_review = subparsers.add_parser("render-review", help="Generate Markdown review sheets & selections.yaml")
    p_review.add_argument("--ranked", type=Path, default=Path("data/03_triage_ranked.jsonl"))
    p_review.add_argument("--harvested-dir", type=Path, default=Path("data/02_harvested_raw"))
    p_review.add_argument("--out-dir", type=Path, default=Path("data/03_review_sheets"))
    p_review.add_argument("--top-failures", type=int, default=25)
    p_review.add_argument("--top-healthy", type=int, default=10)
    p_review.add_argument("--reviewer", type=str, default="human_reviewer")

    p_final = subparsers.add_parser("finalize", help="Promote approved selections to 04_curated_corpus & manifest")
    p_final.add_argument("--selections", type=Path, default=Path("data/03_review_sheets/selections.yaml"))
    p_final.add_argument("--harvested-dir", type=Path, default=Path("data/02_harvested_raw"))
    p_final.add_argument("--out-dir", type=Path, default=Path("data/04_curated_corpus"))
    p_final.add_argument("--manifest", type=Path, default=Path("data/corpus_manifest.json"))
    p_final.add_argument("--no-clean", dest="clean_existing", action="store_false", default=True)

    args = parser.parse_args()
    if args.command == "render-review":
        render_review_sheets(
            args.ranked,
            args.out_dir,
            harvested_dir=args.harvested_dir,
            top_failures=args.top_failures,
            top_healthy=args.top_healthy,
            reviewer=args.reviewer,
        )
    elif args.command == "finalize":
        finalize_curated_corpus(
            args.selections,
            args.harvested_dir,
            args.out_dir,
            args.manifest,
            clean_existing=args.clean_existing,
        )


if __name__ == "__main__":
    main()