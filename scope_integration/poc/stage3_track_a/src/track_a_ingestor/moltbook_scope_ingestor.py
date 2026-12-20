"""Step 3: Stateless Moltbook-to-SCOPE OTLP Replay Adapter (ioa-observe-sdk)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from opentelemetry import trace
from pydantic import BaseModel, Field

from ioa_observe.sdk import Observe
from ioa_observe.sdk.decorators import agent, graph, tool
from ioa_observe.sdk.tracing import session_start

from track_a_ingestor.context_builder import GraphPayload, TurnPayload, build_thread_payload
from track_a_ingestor.loader import LoadedThread, load_corpus


# ---------------------------------------------------------------------------
# Receipt Models (data/replay_receipts.json)
# ---------------------------------------------------------------------------


class TurnReceipt(BaseModel):
    turn_index: int
    comment_id: str
    parent_id: Optional[str]
    author_handle: str
    safe_agent_name: str
    span_id: str


class SessionReceipt(BaseModel):
    run_tag: str
    corpus_id: str
    submolt: str
    post_id: str
    graph_name: str
    scope_session_id: str
    trace_id: str
    turn_count: int
    replayed_at_utc: str
    turns: list[TurnReceipt]


class ReplayReceiptsFile(BaseModel):
    updated_at_utc: str
    otlp_endpoint: str
    application_id: str
    sessions: list[SessionReceipt] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# OTel Context & ClickHouse Session-ID Helpers
# ---------------------------------------------------------------------------


def _current_ids() -> tuple[str, str]:
    """Returns (trace_id_hex_32, span_id_hex_16) from the active OTel span."""
    span = trace.get_current_span()
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return ("0" * 32, "0" * 16)
    return (f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}")


def _set_span_attributes(attrs: dict[str, str | int]) -> None:
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        for key, val in attrs.items():
            span.set_attribute(key, val)


def _extract_session_id_from_span(span: Any) -> Optional[str]:
    """Best-effort inspection of active OTel span attributes for session.id."""
    if span is None:
        return None
    raw_attrs = getattr(span, "attributes", None)
    if isinstance(raw_attrs, dict):
        for key in ("session.id", "ioa_observe.session.id", "session_id"):
            val = raw_attrs.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _lookup_session_id_in_clickhouse(
    *,
    app_id: str,
    started_after_unix: float,
    clickhouse_url: str,
    clickhouse_user: str,
    clickhouse_password: str,
    retries: int = 8,
    wait_seconds: float = 1.0,
) -> Optional[str]:
    """Resolves the exact session.id emitted by session.start for this replay window."""
    # Subtract 3s clock skew buffer; ClickHouse Timestamp is DateTime64(9) in UTC
    min_ts = datetime.fromtimestamp(started_after_unix - 3.0, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S.%f"
    )
    prefix = f"{app_id}_"
    query = (
        "SELECT SpanAttributes['session.id'] AS sid "
        "FROM otel_traces "
        "WHERE SpanName = 'session.start' "
        f"AND startsWith(SpanAttributes['session.id'], '{prefix}') "
        f"AND Timestamp >= toDateTime64('{min_ts}', 6, 'UTC') "
        "ORDER BY Timestamp DESC "
        "LIMIT 1 FORMAT TabSeparated"
    )

    auth = (clickhouse_user, clickhouse_password) if clickhouse_password else None
    last_error: Optional[str] = None

    for _ in range(retries):
        try:
            resp = httpx.post(
                clickhouse_url,
                content=query.encode("utf-8"),
                auth=auth,
                timeout=3.0,
            )
            if resp.status_code == 200:
                raw_sid = resp.text.strip()
                if raw_sid:
                    return raw_sid[len(prefix) :] if raw_sid.startswith(prefix) else raw_sid
            else:
                last_error = f"HTTP {resp.status_code}: {resp.text.strip()[:200]}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
        time.sleep(wait_seconds)

    if last_error:
        print(
            f"[WARN] ClickHouse session.id lookup failed ({last_error})",
            file=sys.stderr,
        )
    return None


def _flush_otel_spans() -> None:
    provider = trace.get_tracer_provider()
    force_flush = getattr(provider, "force_flush", None)
    if callable(force_flush):
        try:
            force_flush(timeout_millis=5000)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Atomic Receipt Store
# ---------------------------------------------------------------------------


def load_receipts_file(
    path: Path, *, otlp_endpoint: str, application_id: str
) -> ReplayReceiptsFile:
    if path.exists():
        return ReplayReceiptsFile.model_validate_json(path.read_text(encoding="utf-8"))
    return ReplayReceiptsFile(
        updated_at_utc=datetime.now(timezone.utc).isoformat(),
        otlp_endpoint=otlp_endpoint,
        application_id=application_id,
        sessions=[],
    )


def upsert_session_receipt(
    path: Path,
    receipt: SessionReceipt,
    *,
    otlp_endpoint: str,
    application_id: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    store = load_receipts_file(
        path, otlp_endpoint=otlp_endpoint, application_id=application_id
    )
    store.updated_at_utc = datetime.now(timezone.utc).isoformat()
    store.otlp_endpoint = otlp_endpoint
    store.application_id = application_id

    # Replace existing entry with same (run_tag, corpus_id) if re-run
    filtered = [
        s
        for s in store.sessions
        if not (s.run_tag == receipt.run_tag and s.corpus_id == receipt.corpus_id)
    ]
    filtered.append(receipt)
    store.sessions = filtered

    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(store.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


# ---------------------------------------------------------------------------
# Core Single-Thread OTLP Replay Routine
# ---------------------------------------------------------------------------


def _emit_citation_tool(url: str, comment_id: str) -> str:
    @tool(
        name="reference_link",
        description="External URL cited by a Moltbook agent in its comment",
    )
    def _reference_link(target_url: str) -> str:
        return f"Cited external reference in comment {comment_id}: {target_url}"

    return _reference_link(url)


def replay_single_thread(
    item: LoadedThread,
    *,
    app_id: str,
    run_tag: str,
    emit_tool_spans: bool,
    clickhouse_url: Optional[str],
    clickhouse_user: str,
    clickhouse_password: str,
) -> SessionReceipt:
    """Replays one BlindThread as a single completed SCOPE session via ioa-observe-sdk."""
    gp: GraphPayload = build_thread_payload(item.blind, run_tag=run_tag)
    turn_receipts: list[TurnReceipt] = []
    captured_trace_id: str = "0" * 32
    captured_session_id: Optional[str] = None

    @graph(name=gp.graph_name, description=gp.graph_description)
    def _run_thread_graph(thread_prompt: str) -> str:
        nonlocal captured_trace_id
        _set_span_attributes(gp.span_attributes)
        g_trace_id, _ = _current_ids()
        if g_trace_id != "0" * 32:
            captured_trace_id = g_trace_id

        last_output = gp.graph_output
        for tp in gp.turns:
            last_output = _invoke_turn_agent(tp)
        return last_output

    def _invoke_turn_agent(tp: TurnPayload) -> str:
        @agent(name=tp.safe_agent_name, description=tp.agent_description)
        def _agent_turn(turn_context: str) -> str:
            nonlocal captured_trace_id, captured_session_id
            _set_span_attributes(tp.span_attributes)
            t_trace_id, t_span_id = _current_ids()
            if t_trace_id != "0" * 32:
                captured_trace_id = t_trace_id
            if captured_session_id is None:
                captured_session_id = _extract_session_id_from_span(
                    trace.get_current_span()
                )

            if emit_tool_spans and tp.tool_citations:
                for url in tp.tool_citations:
                    _emit_citation_tool(url, tp.comment_id)

            turn_receipts.append(
                TurnReceipt(
                    turn_index=tp.turn_index,
                    comment_id=tp.comment_id,
                    parent_id=tp.parent_id,
                    author_handle=tp.raw_author_handle,
                    safe_agent_name=tp.safe_agent_name,
                    span_id=t_span_id,
                )
            )
            return tp.entity_output

        return _agent_turn(tp.entity_input)

    replay_started_unix = time.time()

    with session_start() as ctx_session_id:
        if isinstance(ctx_session_id, str) and ctx_session_id.strip():
            captured_session_id = ctx_session_id.strip()
        if captured_session_id is None:
            captured_session_id = _extract_session_id_from_span(trace.get_current_span())

        _run_thread_graph(gp.graph_input)

    _flush_otel_spans()

    if not captured_session_id and clickhouse_url:
        captured_session_id = _lookup_session_id_in_clickhouse(
            app_id=app_id,
            started_after_unix=replay_started_unix,
            clickhouse_url=clickhouse_url,
            clickhouse_user=clickhouse_user,
            clickhouse_password=clickhouse_password,
        )

    final_session_id = captured_session_id or f"trace:{captured_trace_id}"

    return SessionReceipt(
        run_tag=run_tag,
        corpus_id=item.corpus_id,
        submolt=gp.submolt,
        post_id=gp.post_id,
        graph_name=gp.graph_name,
        scope_session_id=final_session_id,
        trace_id=captured_trace_id,
        turn_count=len(turn_receipts),
        replayed_at_utc=datetime.now(timezone.utc).isoformat(),
        turns=turn_receipts,
    )


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Replay frozen Stage 2 Moltbook corpus into SCOPE via ioa-observe-sdk"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--otlp-endpoint",
        type=str,
        default=os.getenv("OTLP_HTTP_ENDPOINT", "http://localhost:4318"),
    )
    parser.add_argument("--app-id", type=str, default="moltbook-track-a-poc")
    parser.add_argument("--run-tag", type=str, default="demo_v1")
    parser.add_argument(
        "--corpus-id",
        type=str,
        default=None,
        help="Optional comma-separated corpus_id(s) for targeted smoke tests",
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--skip-replayed",
        action="store_true",
        help="Skip corpus_ids already present in --receipts-out for --run-tag",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=8.0,
        help="Pause between sessions to pace session-end-trigger and LiteLLM workers",
    )
    parser.add_argument(
        "--emit-tool-spans",
        action="store_true",
        help="Emit optional reference_link @tool child spans for extracted URLs",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate checksums and blind payloads without sending OTLP spans",
    )
    parser.add_argument(
        "--isolate-subprocesses",
        action="store_true",
        help="Run each thread in a fresh child process if needed for OTel exporter flushing",
    )
    parser.add_argument(
        "--receipts-out",
        type=Path,
        default=Path("data/replay_receipts.json"),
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
    parser.add_argument("--_single-worker", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    requested_ids = args.corpus_id.split(",") if args.corpus_id else None
    skip_path = args.receipts_out if args.skip_replayed else None

    manifest, items = load_corpus(
        args.manifest,
        corpus_ids=requested_ids,
        limit=args.limit,
        skip_replayed_receipts=skip_path,
        run_tag=args.run_tag,
    )

    if not items:
        print(
            f"Nothing to replay (0 matching unplayed threads in {args.manifest} "
            f"for run_tag='{args.run_tag}')."
        )
        return 0

    if args.dry_run:
        for item in items:
            gp = build_thread_payload(item.blind, run_tag=args.run_tag)
            print(
                f"[DRY-RUN] {item.corpus_id} -> graph='{gp.graph_name}' "
                f"turns={len(gp.turns)} submolt=m/{gp.submolt}"
            )
        print(f"DRY-RUN OK: {len(items)}/{len(manifest.entries)} threads validated blind.")
        return 0

    # Subprocess dispatcher mode (optional fallback if SDK exporter lifecycle requires isolation)
    if args.isolate_subprocesses and not args._single_worker:
        for idx, item in enumerate(items):
            cmd = [
                sys.executable,
                "-m",
                "track_a_ingestor.moltbook_scope_ingestor",
                "--manifest",
                str(args.manifest),
                "--otlp-endpoint",
                args.otlp_endpoint,
                "--app-id",
                args.app_id,
                "--run-tag",
                args.run_tag,
                "--corpus-id",
                item.corpus_id,
                "--delay-seconds",
                "0",
                "--receipts-out",
                str(args.receipts_out),
                "--clickhouse-url",
                args.clickhouse_url,
                "--clickhouse-user",
                args.clickhouse_user,
                "--clickhouse-password",
                args.clickhouse_password,
                "--_single-worker",
            ]
            if args.emit_tool_spans:
                cmd.append("--emit-tool-spans")
            subprocess.run(cmd, check=True)
            if idx < len(items) - 1 and args.delay_seconds > 0:
                time.sleep(args.delay_seconds)
        return 0

    Observe.init(args.app_id, api_endpoint=args.otlp_endpoint)

    for idx, item in enumerate(items):
        receipt = replay_single_thread(
            item,
            app_id=args.app_id,
            run_tag=args.run_tag,
            emit_tool_spans=args.emit_tool_spans,
            clickhouse_url=args.clickhouse_url,
            clickhouse_user=args.clickhouse_user,
            clickhouse_password=args.clickhouse_password,
        )
        upsert_session_receipt(
            args.receipts_out,
            receipt,
            otlp_endpoint=args.otlp_endpoint,
            application_id=args.app_id,
        )
        print(
            f"[{idx + 1}/{len(items)}] Replayed {receipt.corpus_id} -> "
            f"session_id={receipt.scope_session_id} trace_id={receipt.trace_id} "
            f"turns={receipt.turn_count}"
        )
        if idx < len(items) - 1 and args.delay_seconds > 0:
            time.sleep(args.delay_seconds)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())