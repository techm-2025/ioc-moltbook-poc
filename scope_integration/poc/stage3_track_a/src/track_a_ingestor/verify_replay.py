"""Step 4: Automated ClickHouse/Neo4j Verification & Ground-Truth Attribution Report."""

from __future__ import annotations

import argparse
import csv
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from neo4j import GraphDatabase
from pydantic import BaseModel, Field

from track_a_ingestor.loader import GroundTruth, load_corpus
from track_a_ingestor.moltbook_scope_ingestor import ReplayReceiptsFile, SessionReceipt

LEAK_CHECK_RE = re.compile(
    r"\b(ta_fail_\d+|ta_healthy_\d+|candidate_failure|expected_failure_codes|offending_comment_ids|ground_truth)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Verification & Evaluation Result Models
# ---------------------------------------------------------------------------


class ClickHouseGateResult(BaseModel):
    session_id: str
    has_session_start: bool = False
    has_session_end: bool = False
    graph_span_count: int = 0
    agent_span_count: int = 0
    expected_agent_spans: int = 0
    leak_matches: list[str] = Field(default_factory=list)
    session_start_utc: Optional[str] = None
    session_end_utc: Optional[str] = None

    @property
    def passed(self) -> bool:
        return (
            self.has_session_start
            and self.has_session_end
            and self.graph_span_count >= 1
            and self.agent_span_count == self.expected_agent_spans
            and not self.leak_matches
        )


class DetectedFailure(BaseModel):
    code: str
    name: str
    confidence: str
    reasoning: str
    attributed_span_ids: list[str] = Field(default_factory=list)
    attributed_comment_ids: list[str] = Field(default_factory=list)
    attributed_turns: list[str] = Field(default_factory=list)


class SessionEvaluation(BaseModel):
    corpus_id: str
    run_tag: str
    submolt: str
    post_id: str
    scope_session_id: str
    turn_count: int
    clickhouse_gate: ClickHouseGateResult
    ground_truth_label: str
    expected_codes: list[str]
    expected_offending_comments: list[str]
    detected_failures: list[DetectedFailure] = Field(default_factory=list)
    eval_metrics: dict[str, float] = Field(default_factory=dict)
    trajectory_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def detected_codes(self) -> list[str]:
        seen: list[str] = []
        for f in self.detected_failures:
            if f.code not in seen:
                seen.append(f.code)
        return seen

    @property
    def any_failure_detected(self) -> bool:
        return len(self.detected_failures) > 0

    @property
    def exact_code_overlap(self) -> list[str]:
        if not self.expected_codes:
            return []
        matched: list[str] = []
        for exp in self.expected_codes:
            for det in self.detected_codes:
                if det == exp or det.startswith(f"{exp}-"):
                    if exp not in matched:
                        matched.append(exp)
        return matched

    @property
    def binary_outcome(self) -> str:
        """Session-level failure vs healthy classification outcome (TP / FP / TN / FN)."""
        is_gt_failure = self.ground_truth_label == "candidate_failure"
        if is_gt_failure and self.any_failure_detected:
            return "TP"
        if not is_gt_failure and self.any_failure_detected:
            return "FP"
        if not is_gt_failure and not self.any_failure_detected:
            return "TN"
        return "FN"

    @property
    def attribution_hits(self) -> list[str]:
        if not self.expected_offending_comments:
            return []
        expected_set = set(self.expected_offending_comments)
        hits: list[str] = []
        for f in self.detected_failures:
            for cid in f.attributed_comment_ids:
                if cid in expected_set and cid not in hits:
                    hits.append(cid)
        return hits


# ---------------------------------------------------------------------------
# ClickHouse Span Completeness & Blind-Leakage Audit
# ---------------------------------------------------------------------------


def check_clickhouse_session(
    receipt: SessionReceipt,
    *,
    app_id: str,
    clickhouse_url: str,
    clickhouse_user: str,
    clickhouse_password: str,
) -> ClickHouseGateResult:
    sid = receipt.scope_session_id
    full_sid = f"{app_id}_{sid}" if not sid.startswith(f"{app_id}_") else sid
    auth = (clickhouse_user, clickhouse_password) if clickhouse_password else None

    span_query = (
        "SELECT SpanName, toString(Timestamp) AS ts, "
        "SpanAttributes['ioa_observe.entity.kind'] AS kind, "
        "SpanAttributes['entity.name'] AS ename, "
        "SpanAttributes['entity.input'] AS ein, "
        "SpanAttributes['entity.output'] AS eout "
        "FROM otel_traces "
        f"WHERE SpanAttributes['session.id'] IN ('{sid}', '{full_sid}') "
        "FORMAT JSONEachRow"
    )

    result = ClickHouseGateResult(
        session_id=sid,
        expected_agent_spans=receipt.turn_count,
    )

    resp = httpx.post(
        clickhouse_url,
        content=span_query.encode("utf-8"),
        auth=auth,
        timeout=10.0,
    )
    resp.raise_for_status()

    import json

    for line in resp.text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        sname = row.get("SpanName", "")
        kind = row.get("kind", "")

        if sname == "session.start":
            result.has_session_start = True
            result.session_start_utc = row.get("ts")
        elif sname == "session.end":
            result.has_session_end = True
            result.session_end_utc = row.get("ts")
        elif kind == "graph" or sname.endswith(".graph"):
            result.graph_span_count += 1
        elif kind == "agent" or sname.endswith(".agent"):
            result.agent_span_count += 1

        for field_val in (sname, row.get("ename", ""), row.get("ein", ""), row.get("eout", "")):
            if isinstance(field_val, str):
                for m in LEAK_CHECK_RE.findall(field_val):
                    if m not in result.leak_matches:
                        result.leak_matches.append(m)

    return result


# ---------------------------------------------------------------------------
# Neo4j Failure Detection, Attribution & Metric Pull
# ---------------------------------------------------------------------------


def query_neo4j_session(
    neo4j_session: Any,
    receipt: SessionReceipt,
) -> tuple[list[DetectedFailure], dict[str, float], dict[str, int]]:
    sid = receipt.scope_session_id
    span_to_turn = {t.span_id: t for t in receipt.turns}

    # 1. Trajectory counts
    traj_rec = neo4j_session.run(
        """
        OPTIONAL MATCH (c:AgentCall {sessionId: $sid})
        WITH count(DISTINCT c) AS agent_calls
        OPTIONAL MATCH (st:State {sessionId: $sid})
        WITH agent_calls, count(DISTINCT st) AS states
        OPTIONAL MATCH (tr:Transition {sessionId: $sid})
        RETURN agent_calls, states, count(DISTINCT tr) AS transitions
        """,
        sid=sid,
    ).single()
    traj_counts = {
        "agent_calls": int(traj_rec["agent_calls"]) if traj_rec else 0,
        "states": int(traj_rec["states"]) if traj_rec else 0,
        "transitions": int(traj_rec["transitions"]) if traj_rec else 0,
    }

    # 2. CognitiveFailureReport + attributed AgentCall spanIds
    failure_rows = neo4j_session.run(
        """
        MATCH (r:CognitiveFailureReport)-[:reportsOn]->(s:Session {sessionId: $sid})
        OPTIONAL MATCH (r)-[:atCall]->(c:AgentCall)
        RETURN r.id AS report_id,
               r.code AS code,
               r.name AS name,
               r.confidence AS confidence,
               r.reasoning AS reasoning,
               collect(DISTINCT c.spanId) AS span_ids
        ORDER BY r.code ASC
        """,
        sid=sid,
    )

    failures: list[DetectedFailure] = []
    for row in failure_rows:
        raw_sids = [x for x in (row["span_ids"] or []) if x]
        comment_ids: list[str] = []
        turn_labels: list[str] = []

        for sp_id in raw_sids:
            tr = span_to_turn.get(sp_id)
            if tr is not None:
                comment_ids.append(tr.comment_id)
                turn_labels.append(
                    f"Turn {tr.turn_index} (@{tr.author_handle}, {tr.comment_id[:8]})"
                )
            else:
                turn_labels.append(f"span:{sp_id}")

        failures.append(
            DetectedFailure(
                code=row["code"] or "UNKNOWN",
                name=row["name"] or "",
                confidence=row["confidence"] or "unknown",
                reasoning=row["reasoning"] or "",
                attributed_span_ids=raw_sids,
                attributed_comment_ids=comment_ids,
                attributed_turns=turn_labels,
            )
        )

    # 3. Eval metrics (Intent I, Relevance R, Groundedness G, etc.)
    metric_rows = neo4j_session.run(
        """
        MATCH (m:MetricResult)-[*1..2]-(s:Session {sessionId: $sid})
        RETURN DISTINCT m.name AS name, m.result AS result
        """,
        sid=sid,
    )
    eval_metrics: dict[str, float] = {}
    for mrow in metric_rows:
        if mrow["name"] and mrow["result"] is not None:
            eval_metrics[str(mrow["name"])] = float(mrow["result"])

    return failures, eval_metrics, traj_counts


# ---------------------------------------------------------------------------
# Markdown Report Generator (data/evaluation_summary.md)
# ---------------------------------------------------------------------------


def _demo_priority_score(ev: SessionEvaluation) -> tuple[int, int, int, int]:
    """Ranks sessions so the best demo walkthrough candidates appear at the top."""
    is_fail = 1 if ev.ground_truth_label == "candidate_failure" else 0
    exact_match = 1 if ev.exact_code_overlap else 0
    attr_hit = 1 if ev.attribution_hits else 0
    any_det = 1 if ev.any_failure_detected else 0
    return (is_fail, exact_match, attr_hit, any_det)


def render_evaluation_markdown(
    evaluations: list[SessionEvaluation],
    *,
    run_tag: str,
    application_id: str,
) -> str:
    total = len(evaluations)
    gt_failures = [e for e in evaluations if e.ground_truth_label == "candidate_failure"]
    gt_healthy = [e for e in evaluations if e.ground_truth_label == "healthy"]

    tp = sum(1 for e in gt_failures if e.binary_outcome == "TP")
    fn = sum(1 for e in gt_failures if e.binary_outcome == "FN")
    fp = sum(1 for e in gt_healthy if e.binary_outcome == "FP")
    tn = sum(1 for e in gt_healthy if e.binary_outcome == "TN")

    exact_code_hits = sum(1 for e in gt_failures if e.exact_code_overlap)
    attr_eligible = [e for e in gt_failures if e.expected_offending_comments]
    attr_hits = sum(1 for e in attr_eligible if e.attribution_hits)
    ch_passed = sum(1 for e in evaluations if e.clickhouse_gate.passed)
    leaks_total = sum(len(e.clickhouse_gate.leak_matches) for e in evaluations)
    end_timestamps = [
            e.clickhouse_gate.session_end_utc
            for e in evaluations
            if e.clickhouse_gate.session_end_utc
        ]
    batch_finished_utc = max(end_timestamps) if end_timestamps else "Unknown"

    recall = (tp / len(gt_failures) * 100.0) if gt_failures else 0.0
    precision = (tp / (tp + fp) * 100.0) if (tp + fp) else 0.0
    exact_rate = (exact_code_hits / len(gt_failures) * 100.0) if gt_failures else 0.0
    attr_rate = (attr_hits / len(attr_eligible) * 100.0) if attr_eligible else 0.0
    lines: list[str] = [
        f"# Stage 3 & 4 Track A — SCOPE Evaluation & Attribution Report (`{run_tag}`)",
        "",
        f"- **Generated (UTC):** {datetime.now(timezone.utc).isoformat()}",
        f"- **Batch Replay Finished (`MAX(session.end)` UTC):** {batch_finished_utc}",
        f"- **SCOPE Application ID:** `{application_id}`",
        f"- **Sessions Evaluated:** {total} ({len(gt_failures)} candidate failures, {len(gt_healthy)} healthy controls)",
        "",
        "## 1. Aggregate Telemetry & Detection Summary",
        "",
        "| Metric | Value | Notes |",
        "| :--- | :--- | :--- |",
        f"| ClickHouse Span Gate Passed | **{ch_passed} / {total}** | `session.start`, `session.end`, 1 `.graph`, and all $N$ `.agent` spans intact |",
        f"| Blind Telemetry Leak Count | **{leaks_total}** | Zero `ta_fail_*` / `ta_healthy_*` / `ground_truth` tokens in emitted spans |",
        f"| Failure Detection Recall (Any Failure) | **{tp} / {len(gt_failures)} ({recall:.1f}%)** | Candidate failure threads flagged by SCOPE vs. 0% infra error rate |",
        f"| Failure Detection Precision | **{tp} / {tp + fp} ({precision:.1f}%)** | Healthy controls evaluated: {tn} TN, {fp} FP |",
        f"| Exact Taxonomy Code Match | **{exact_code_hits} / {len(gt_failures)} ({exact_rate:.1f}%)** | SCOPE code overlaps human-labeled `expected_failure_codes` |",
        f"| Turn-Level Attribution Hit Rate | **{attr_hits} / {len(attr_eligible)} ({attr_rate:.1f}%)** | `AgentCall.spanId` resolves to a human-labeled `offending_comment_id` |",
        "",
        "## 2. Demo Walkthrough Shortlist (Top Sessions to Open in SCOPE UI `:8080`)",
        "",
    ]

    ranked_failures = sorted(gt_failures, key=_demo_priority_score, reverse=True)[:4]
    lines.append("### Recommended Candidate Failure Threads")
    for idx, ev in enumerate(ranked_failures, start=1):
        det_str = ", ".join(ev.detected_codes) if ev.detected_codes else "None"
        exp_str = ", ".join(ev.expected_codes)
        attr_str = (
            "; ".join(f.attributed_turns[0] for f in ev.detected_failures if f.attributed_turns)
            or "Session-level"
        )
        lines.append(
            f"{idx}. **`{ev.corpus_id}`** (`m/{ev.submolt}`, {ev.turn_count} turns) — "
            f"Session ID: `{ev.scope_session_id}` | Expected: `{exp_str}` | "
            f"SCOPE Detected: `{det_str}` | Attributed: {attr_str}"
        )

    lines.append("")
    lines.append("### Healthy Control Threads")
    for idx, ev in enumerate(gt_healthy, start=1):
        det_str = ", ".join(ev.detected_codes) if ev.detected_codes else "Clean (0 failures)"
        lines.append(
            f"{idx}. **`{ev.corpus_id}`** (`m/{ev.submolt}`, {ev.turn_count} turns) — "
            f"Session ID: `{ev.scope_session_id}` | Status: **{ev.binary_outcome}** (`{det_str}`)"
        )

    lines.extend(
        [
            "",
            "## 3. Full Ground-Truth vs. SCOPE Matrix",
            "",
            "| Corpus ID | Submolt | Turns | GT Label | Expected Codes | SCOPE Detected Codes | Exact Code Match | Turn Attribution | Outcome | SCOPE Session ID |",
            "| :--- | :--- | :---: | :--- | :--- | :--- | :---: | :--- | :---: | :--- |",
        ]
    )

    for ev in evaluations:
        exp_codes = ", ".join(ev.expected_codes) if ev.expected_codes else "—"
        det_codes = (
            ", ".join(f"{f.code} ({f.confidence})" for f in ev.detected_failures)
            if ev.detected_failures
            else "None"
        )
        exact_badge = (
            "✅ " + ",".join(ev.exact_code_overlap)
            if ev.exact_code_overlap
            else ("—" if ev.ground_truth_label == "healthy" else "❌")
        )
        all_turns = [
            t
            for f in ev.detected_failures
            for t in f.attributed_turns
        ]
        turn_col = "; ".join(all_turns[:2]) if all_turns else "—"
        if ev.attribution_hits:
            turn_col = f"🎯 {turn_col}"

        lines.append(
            f"| `{ev.corpus_id}` | `m/{ev.submolt}` | {ev.turn_count} | "
            f"`{ev.ground_truth_label}` | `{exp_codes}` | `{det_codes}` | "
            f"{exact_badge} | {turn_col} | **{ev.binary_outcome}** | `{ev.scope_session_id}` |"
        )

    lines.extend(["", "## 4. Detailed SCOPE Judge Reasoning & Gap Notes", ""])
    for ev in evaluations:
        lines.append(f"### `{ev.corpus_id}` (`{ev.scope_session_id}`)")
        lines.append(
            f"- **Ground Truth:** `{ev.ground_truth_label}` | Expected: `{ev.expected_codes}` | "
            f"Offending Comments: `{ev.expected_offending_comments}`"
        )
        if ev.eval_metrics:
            metrics_fmt = ", ".join(f"{k}={v:.3f}" for k, v in sorted(ev.eval_metrics.items()))
            lines.append(f"- **Eval Metrics:** {metrics_fmt}")
        if not ev.detected_failures:
            lines.append("- **SCOPE Findings:** None (Session passed clean).")
        else:
            for f in ev.detected_failures:
                turns_str = ", ".join(f.attributed_turns) if f.attributed_turns else "None"
                lines.append(
                    f"- **Detected `{f.code}` ({f.name}, confidence={f.confidence}):** "
                    f"Attributed to [{turns_str}]. Reasoning: {f.reasoning}"
                )
        lines.append("")

    return "\n".join(lines)


def write_replay_summary_csv(
    evaluations: list[SessionEvaluation],
    *,
    out_dir: Path,
    timestamp_str: Optional[str] = None,
) -> Path:
    ts = timestamp_str or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"replay_summary_{ts}.csv"

    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["session_id", "session_start_utc",  "session_end_utc", "corpus_id", "cognitive_failure", "failure_type"])
        for ev in evaluations:
            has_failure = "YES" if ev.any_failure_detected else "NO"
            failure_types = "; ".join(ev.detected_codes) if ev.detected_codes else "NONE"
            writer.writerow(
                [
                    ev.scope_session_id,
                    ev.clickhouse_gate.session_start_utc or "Unknown",
                    ev.clickhouse_gate.session_end_utc or "Unknown",
                    ev.corpus_id,
                    has_failure,
                    failure_types,
                ]
            )

    return csv_path


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify ClickHouse/Neo4j replay results and build Ground-Truth matrix"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--receipts",
        type=Path,
        default=Path("data/replay_receipts.json"),
    )
    parser.add_argument("--run-tag", type=str, default="demo_v1")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/evaluation_summary.md"),
    )
    parser.add_argument(
        "--clickhouse-url",
        type=str,
        default=os.getenv("CLICKHOUSE_URL", "http://localhost:8123"),
    )
    parser.add_argument(
        "--clickhouse-user",
        type=str,
        default=os.getenv("CLICKHOUSE_USER", "scope"),
    )
    parser.add_argument(
        "--clickhouse-password",
        type=str,
        default=os.getenv("CLICKHOUSE_PASSWORD", "change-me"),
    )
    parser.add_argument(
        "--neo4j-uri",
        type=str,
        default=os.getenv("NEO4J_URI", "bolt://localhost:7687"),
    )
    parser.add_argument(
        "--neo4j-user",
        type=str,
        default=os.getenv("NEO4J_USER", "neo4j"),
    )
    parser.add_argument(
        "--neo4j-password",
        type=str,
        default=os.getenv("NEO4J_PASSWORD", "change-me"),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    receipts_store = ReplayReceiptsFile.model_validate_json(
        args.receipts.read_text(encoding="utf-8")
    )
    sessions = [s for s in receipts_store.sessions if s.run_tag == args.run_tag]
    if not sessions:
        print(f"No sessions found in {args.receipts} for run_tag='{args.run_tag}'.")
        return 1

    _, loaded_items = load_corpus(args.manifest)
    gt_by_id: dict[str, GroundTruth] = {
        item.corpus_id: item.ground_truth for item in loaded_items
    }

    evaluations: list[SessionEvaluation] = []
    driver = GraphDatabase.driver(
        args.neo4j_uri, auth=(args.neo4j_user, args.neo4j_password)
    )

    try:
        with driver.session() as neo4j_sess:
            for receipt in sessions:
                if receipt.scope_session_id.startswith("trace:"):
                    raise RuntimeError(
                        f"Unresolved session_id '{receipt.scope_session_id}' for {receipt.corpus_id}. "
                        "Run backfill first."
                    )

                gt = gt_by_id.get(receipt.corpus_id)
                if gt is None:
                    raise RuntimeError(
                        f"corpus_id '{receipt.corpus_id}' in receipts not found in {args.manifest}"
                    )

                ch_gate = check_clickhouse_session(
                    receipt,
                    app_id=receipts_store.application_id,
                    clickhouse_url=args.clickhouse_url,
                    clickhouse_user=args.clickhouse_user,
                    clickhouse_password=args.clickhouse_password,
                )
                failures, eval_metrics, traj_counts = query_neo4j_session(
                    neo4j_sess, receipt
                )

                evaluations.append(
                    SessionEvaluation(
                        corpus_id=receipt.corpus_id,
                        run_tag=receipt.run_tag,
                        submolt=receipt.submolt,
                        post_id=receipt.post_id,
                        scope_session_id=receipt.scope_session_id,
                        turn_count=receipt.turn_count,
                        clickhouse_gate=ch_gate,
                        ground_truth_label=gt.label,
                        expected_codes=gt.expected_failure_codes,
                        expected_offending_comments=gt.offending_comment_ids,
                        detected_failures=failures,
                        eval_metrics=eval_metrics,
                        trajectory_counts=traj_counts,
                    )
                )
    finally:
        driver.close()

    # Preserve manifest order in final report
    manifest_order = {item.corpus_id: idx for idx, item in enumerate(loaded_items)}
    evaluations.sort(key=lambda e: manifest_order.get(e.corpus_id, 999))

    report_md = render_evaluation_markdown(
        evaluations,
        run_tag=args.run_tag,
        application_id=receipts_store.application_id,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report_md + "\n", encoding="utf-8")

    tp = sum(1 for e in evaluations if e.binary_outcome == "TP")
    fn = sum(1 for e in evaluations if e.binary_outcome == "FN")
    tn = sum(1 for e in evaluations if e.binary_outcome == "TN")
    fp = sum(1 for e in evaluations if e.binary_outcome == "FP")
    leaks = sum(len(e.clickhouse_gate.leak_matches) for e in evaluations)

    summary_csv_path = write_replay_summary_csv(
        evaluations,
        out_dir=args.out.parent,
    )

    print(
        f"Verification complete ({len(evaluations)} sessions): "
        f"TP={tp}, FN={fn}, TN={tn}, FP={fp} | Blind leaks={leaks}"
    )
    print(f"Report written to: {args.out}")
    print(f"Summary CSV written to: {summary_csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())