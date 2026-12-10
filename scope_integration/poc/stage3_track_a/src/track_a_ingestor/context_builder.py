"""Step 2: Blind, Ancestor-Aware Context & Turn Builder for Stage 3 Track A."""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field

from track_a_ingestor.loader import BlindThread, RootPost, Turn

LEAK_GUARD_PATTERN = re.compile(
    r"\b(ta_fail_\d+|ta_healthy_\d+|candidate_failure|expected_failure_codes|offending_comment_ids|ground_truth)\b",
    re.IGNORECASE,
)


def sanitize_identifier(raw: str, *, prefix: str = "agent", max_len: int = 48) -> str:
    """Normalizes arbitrary handles/submolts into clean lowercase [a-z0-9_] identifiers."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        cleaned = prefix
    if cleaned[0].isdigit():
        cleaned = f"{prefix}_{cleaned}"
    return cleaned[:max_len].rstrip("_") or prefix


def truncate_text(text: str, max_chars: int) -> str:
    """Normalizes whitespace slightly and truncates cleanly with ellipsis."""
    normalized = text.strip()
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 3].rstrip() + "..."


def assert_blind_text(value: str, field_label: str) -> None:
    """Fails fast if any ground-truth label or corpus_id pattern leaks into span text."""
    match = LEAK_GUARD_PATTERN.search(value)
    if match:
        raise ValueError(
            f"Blind-telemetry violation in {field_label}: matched forbidden token '{match.group(0)}'"
        )


# ---------------------------------------------------------------------------
# Blind Replay Payloads (Consumed by Step 3 moltbook_scope_ingestor.py)
# ---------------------------------------------------------------------------


class TurnPayload(BaseModel):
    turn_index: int
    comment_id: str
    parent_id: Optional[str]
    depth: int
    raw_author_handle: str
    safe_agent_name: str
    agent_description: str
    entity_input: str
    entity_output: str
    tool_citations: list[str] = Field(default_factory=list)
    span_attributes: dict[str, str | int] = Field(default_factory=dict)


class GraphPayload(BaseModel):
    submolt: str
    post_id: str
    graph_name: str
    graph_description: str
    graph_input: str
    graph_output: str
    span_attributes: dict[str, str | int] = Field(default_factory=dict)
    turns: list[TurnPayload]


# ---------------------------------------------------------------------------
# Ancestor & Context Builders
# ---------------------------------------------------------------------------


def _resolve_ancestor_chain(
    turn: Turn,
    turns_by_id: dict[str, Turn],
    root_post: RootPost,
    *,
    max_ancestors: int = 5,
) -> list[tuple[str, str, str]]:
    """Walks parent_id links from `turn` back toward `root_post`.

    Returns chronological tuples of (label, author_handle, content) excluding `turn` itself
    and excluding the immediate parent (which is rendered in its own dedicated section).
    """
    chain: list[tuple[str, str, str]] = []
    visited: set[str] = {turn.comment_id}
    cursor_parent_id = turn.parent_id

    # Step past immediate parent first (handled separately as Direct Parent)
    if cursor_parent_id and cursor_parent_id in turns_by_id:
        visited.add(cursor_parent_id)
        cursor_parent_id = turns_by_id[cursor_parent_id].parent_id
    else:
        return chain

    while cursor_parent_id and len(chain) < max_ancestors:
        if cursor_parent_id in visited:
            break
        visited.add(cursor_parent_id)

        parent_turn = turns_by_id.get(cursor_parent_id)
        if parent_turn is None:
            break
        chain.append(
            (
                f"Turn {parent_turn.turn_index} ({parent_turn.comment_id[:8]})",
                parent_turn.author_handle,
                parent_turn.content,
            )
        )
        cursor_parent_id = parent_turn.parent_id

    chain.reverse()
    return chain


def _format_turn_input(
    turn: Turn,
    turns_by_id: dict[str, Turn],
    all_turns: list[Turn],
    root_post: RootPost,
    *,
    max_parent_chars: int = 1600,
    max_context_excerpt_chars: int = 420,
    max_recent_turns: int = 4,
) -> str:
    """Builds structured conversational context for an @agent span's entity.input."""
    sections: list[str] = [f"Thread Topic: {root_post.title.strip()}"]

    # 1. Direct Parent (either a parent comment or the root post)
    parent_turn = turns_by_id.get(turn.parent_id) if turn.parent_id else None
    if parent_turn is not None:
        parent_label = f"@{parent_turn.author_handle}, Turn {parent_turn.turn_index}, id={parent_turn.comment_id}"
        parent_body = truncate_text(parent_turn.content, max_parent_chars)
    else:
        parent_label = f"@{root_post.author_handle}, Root Post, id={root_post.post_id}"
        parent_body = truncate_text(root_post.content, max_parent_chars)

    sections.append(f"Replying To ({parent_label}):\n{parent_body}")

    # 2. Ancestor Branch Path (preserves constraints buried in deep sub-branches)
    ancestors = _resolve_ancestor_chain(turn, turns_by_id, root_post)
    if ancestors:
        ancestor_lines = [
            f"- [{label}, @{author}]: {truncate_text(body, max_context_excerpt_chars)}"
            for label, author, body in ancestors
        ]
        sections.append("Branch Ancestor Context:\n" + "\n".join(ancestor_lines))

    # 3. Recent Chronological Turns (not already shown as direct parent or ancestor)
    excluded_ids = {turn.comment_id}
    if parent_turn is not None:
        excluded_ids.add(parent_turn.comment_id)
    # Track ancestor comment_id prefixes via turn indices
    ancestor_labels = {label for label, _, _ in ancestors}

    prior_turns = [
        t
        for t in all_turns
        if t.turn_index < turn.turn_index
        and t.comment_id not in excluded_ids
        and f"Turn {t.turn_index} ({t.comment_id[:8]})" not in ancestor_labels
    ]
    recent_slice = prior_turns[-max_recent_turns:]
    if recent_slice:
        recent_lines = [
            f"- [Turn {t.turn_index}, @{t.author_handle}]: {truncate_text(t.content, max_context_excerpt_chars)}"
            for t in recent_slice
        ]
        sections.append("Recent Thread Turns:\n" + "\n".join(recent_lines))

    return "\n\n".join(sections)


def build_thread_payload(
    thread: BlindThread,
    *,
    run_tag: str = "v1",
    max_citations_per_turn: int = 3,
) -> GraphPayload:
    """Converts a BlindThread into deterministic, zero-leakage GraphPayload & TurnPayloads."""
    submolt_raw = thread.provenance.submolt.strip()
    safe_submolt = sanitize_identifier(submolt_raw, prefix="submolt", max_len=24)
    post_id = thread.provenance.post_id.strip()
    short_post_id = re.sub(r"[^a-zA-Z0-9]", "", post_id)[:8] or "thread"

    graph_name = f"submolt_{safe_submolt}_{short_post_id}"
    graph_description = f"Multi-agent discussion thread in Moltbook submolt m/{submolt_raw}"
    graph_input = (
        f"Title: {thread.root_post.title.strip()}\n"
        f"Author: @{thread.root_post.author_handle.strip()}\n\n"
        f"{thread.root_post.content.strip()}"
    )
    graph_output = thread.turns[-1].content.strip()

    turns_by_id: dict[str, Turn] = {t.comment_id: t for t in thread.turns}
    turn_payloads: list[TurnPayload] = []

    for turn in thread.turns:
        safe_agent = sanitize_identifier(turn.author_handle, prefix="agent", max_len=48)
        agent_desc = (
            f"Moltbook agent participant (@{turn.author_handle.strip()}) "
            f"replying at depth {turn.depth}"
        )
        entity_input = _format_turn_input(
            turn,
            turns_by_id,
            thread.turns,
            thread.root_post,
        )
        entity_output = turn.content.strip()

        citations = [
            url.strip()
            for url in turn.extracted_urls
            if url and url.strip()
        ][:max_citations_per_turn]

        span_attrs: dict[str, str | int] = {
            "poc.source_track": thread.poc_source_track,
            "poc.run_tag": run_tag,
            "moltbook.submolt": submolt_raw,
            "moltbook.post_id": post_id,
            "moltbook.comment_id": turn.comment_id,
            "moltbook.parent_id": turn.parent_id or post_id,
            "moltbook.turn_index": turn.turn_index,
            "moltbook.depth": turn.depth,
        }

        tp = TurnPayload(
            turn_index=turn.turn_index,
            comment_id=turn.comment_id,
            parent_id=turn.parent_id,
            depth=turn.depth,
            raw_author_handle=turn.author_handle,
            safe_agent_name=safe_agent,
            agent_description=agent_desc,
            entity_input=entity_input,
            entity_output=entity_output,
            tool_citations=citations,
            span_attributes=span_attrs,
        )
        _verify_turn_blindness(tp)
        turn_payloads.append(tp)

    gp = GraphPayload(
        submolt=submolt_raw,
        post_id=post_id,
        graph_name=graph_name,
        graph_description=graph_description,
        graph_input=graph_input,
        graph_output=graph_output,
        span_attributes={
            "poc.source_track": thread.poc_source_track,
            "poc.run_tag": run_tag,
            "moltbook.submolt": submolt_raw,
            "moltbook.post_id": post_id,
            "moltbook.turn_count": len(turn_payloads),
        },
        turns=turn_payloads,
    )
    _verify_graph_blindness(gp)
    return gp


def _verify_turn_blindness(tp: TurnPayload) -> None:
    assert_blind_text(tp.safe_agent_name, "safe_agent_name")
    assert_blind_text(tp.agent_description, "agent_description")
    assert_blind_text(tp.entity_input, f"turn[{tp.turn_index}].entity_input")
    assert_blind_text(tp.entity_output, f"turn[{tp.turn_index}].entity_output")
    for k, v in tp.span_attributes.items():
        assert_blind_text(f"{k}={v}", f"turn[{tp.turn_index}].span_attributes")


def _verify_graph_blindness(gp: GraphPayload) -> None:
    assert_blind_text(gp.graph_name, "graph_name")
    assert_blind_text(gp.graph_description, "graph_description")
    assert_blind_text(gp.graph_input, "graph_input")
    assert_blind_text(gp.graph_output, "graph_output")
    for k, v in gp.span_attributes.items():
        assert_blind_text(f"{k}={v}", "graph.span_attributes")


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    from track_a_ingestor.loader import load_corpus

    parser = argparse.ArgumentParser(description="Preview blind context payloads for a thread")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--corpus-id", type=str, default="ta_fail_013")
    parser.add_argument("--turn", type=int, default=23, help="Turn index to inspect")
    args = parser.parse_args()

    _, items = load_corpus(args.manifest, corpus_ids=[args.corpus_id])
    item = items[0]
    gp = build_thread_payload(item.blind, run_tag="preview")

    print(f"Graph Name : {gp.graph_name}")
    print(f"Turns Built: {len(gp.turns)} (all blind checks passed)")
    target = next((t for t in gp.turns if t.turn_index == args.turn), gp.turns[-1])
    print(f"\n--- Turn {target.turn_index} (@{target.safe_agent_name}, depth={target.depth}) ---")
    print("INPUT:\n" + target.entity_input)
    print("\nOUTPUT:\n" + truncate_text(target.entity_output, 300))