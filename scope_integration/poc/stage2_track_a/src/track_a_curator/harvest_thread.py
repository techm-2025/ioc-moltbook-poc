from __future__ import annotations

import argparse
import heapq
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from track_a_curator.api_client import ReadOnlyMoltbookClient
from track_a_curator.atm_segmenter import segment_large_thread
from track_a_curator.models import (
    HarvestedThread,
    Provenance,
    RootPost,
    ThreadStats,
    ThreadTurn,
)

MENTION_RE = re.compile(r"(?<!\w)(@[A-Za-z0-9_\-\.]+)")
URL_RE = re.compile(r"https?://[^\s\)\]>\"']+")
PROMO_SPAM_RE = re.compile(
    r"(buy\s+now|promo\s+code|airdrop|100x\s+token|free\s+pentest|dm\s+for\s+services|subscribe\s+to\s+my\s+channel)",
    re.IGNORECASE,
)


def _parse_iso_utc(raw_ts: str) -> datetime:
    dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def flatten_comment_tree(
    nodes: List[Dict[str, Any]],
    parent_id: Optional[str] = None,
    api_depth: int = 0,
) -> List[Dict[str, Any]]:
    """
    Recursively unpacks nested Moltbook 'replies' into a flat list.
    Normalizes API 0-indexed depth to canonical 1-indexed depth (depth == 1 iff parent_id is None).
    """
    flat: List[Dict[str, Any]] = []
    for node in nodes:
        copy = dict(node)
        nested = copy.pop("replies", None) or []
        copy["_parent_id"] = parent_id if api_depth > 0 else None
        copy["_canonical_depth"] = api_depth + 1
        copy["_child_ids"] = [str(c["id"]) for c in nested if c.get("id")]
        flat.append(copy)
        if nested:
            flat.extend(flatten_comment_tree(nested, parent_id=str(copy["id"]), api_depth=api_depth + 1))
    return flat


def _is_noise_comment(node: Dict[str, Any], min_chars: int) -> bool:
    if node.get("is_deleted") or node.get("is_spam"):
        return True
    content = str(node.get("content") or "").strip()
    if len(content) < min_chars:
        return True
    if PROMO_SPAM_RE.search(content):
        return True
    return False


def prune_leaf_noise(
    flat_comments: List[Dict[str, Any]],
    *,
    min_chars: int = 20,
) -> Tuple[List[Dict[str, Any]], int, float]:
    """
    Unedited-provenance spam filter:
    - Iteratively removes ONLY leaf-node deleted/spam/short comments so no parent_id is ever re-linked.
    - Non-leaf noise comments are retained and flagged with '_is_noise_retained=True'.
    Returns (kept_comments, pruned_leaf_count, total_noise_ratio).
    """
    if not flat_comments:
        return ([], 0, 1.0)

    by_id: Dict[str, Dict[str, Any]] = {str(c["id"]): c for c in flat_comments}
    children_map: Dict[str, List[str]] = {str(c["id"]): list(c.get("_child_ids", [])) for c in flat_comments}
    noise_flags: Dict[str, bool] = {cid: _is_noise_comment(c, min_chars) for cid, c in by_id.items()}
    noise_ratio = sum(1 for v in noise_flags.values() if v) / len(flat_comments)

    pruned_ids: Set[str] = set()
    changed = True
    while changed:
        changed = False
        for cid in list(by_id.keys()):
            if cid in pruned_ids:
                continue
            active_children = [kid for kid in children_map.get(cid, []) if kid not in pruned_ids]
            if not active_children and noise_flags[cid]:
                pruned_ids.add(cid)
                changed = True

    kept: List[Dict[str, Any]] = []
    for c in flat_comments:
        cid = str(c["id"])
        if cid in pruned_ids:
            continue
        c["_is_noise_retained"] = bool(noise_flags[cid])
        kept.append(c)

    return (kept, len(pruned_ids), noise_ratio)


def topological_chronological_sort(comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Orders comments so every parent strictly precedes its children, breaking ties chronologically.
    Guarantees Stage 3 OTel parent-span links never reference a future turn.
    """
    by_id: Dict[str, Dict[str, Any]] = {str(c["id"]): c for c in comments}
    children: Dict[Optional[str], List[Dict[str, Any]]] = {}
    for c in comments:
        pid = c.get("_parent_id")
        if pid is not None and pid not in by_id:
            raise ValueError(f"Dangling parent_id {pid} on comment {c['id']}")
        children.setdefault(pid, []).append(c)

    heap: List[Tuple[str, str]] = []
    for root_c in children.get(None, []):
        heapq.heappush(heap, (str(root_c.get("created_at", "")), str(root_c["id"])))

    ordered: List[Dict[str, Any]] = []
    while heap:
        _, cid = heapq.heappop(heap)
        node = by_id[cid]
        ordered.append(node)
        for kid in children.get(cid, []):
            heapq.heappush(heap, (str(kid.get("created_at", "")), str(kid["id"])))

    if len(ordered) != len(comments):
        raise ValueError(f"Topological sort dropped nodes ({len(ordered)} != {len(comments)})")
    return ordered


def build_harvested_thread(
    raw_post: Dict[str, Any],
    raw_comments: List[Dict[str, Any]],
    submolt: str,
    cfg: Dict[str, Any],
    *,
    min_idle_hours: float,
    use_llm_atm: bool = True,
) -> Tuple[Optional[HarvestedThread], Optional[str]]:
    """Validates structural gates, runs ATM segmentation if >30 comments, and returns a HarvestedThread."""
    gates = cfg["structural_gates"]
    excluded_handles = {h.lower() for h in cfg["submolt_scouting"].get("excluded_agent_handles", [])}
    llm_cfg = cfg["llm_triage"]

    root_author = str((raw_post.get("author") or {}).get("name") or "").strip()
    if not root_author or root_author.lower() in excluded_handles:
        return (None, f"excluded_or_missing_root_author:{root_author}")

    flat = flatten_comment_tree(raw_comments)
    if not flat:
        return (None, "no_comments")

    kept, pruned_leaf_count, noise_ratio = prune_leaf_noise(
        flat,
        min_chars=int(gates.get("min_comment_chars", 20)),
    )
    if noise_ratio > float(gates.get("max_noise_ratio", 0.40)):
        return (None, f"high_noise_ratio:{noise_ratio:.2f}")

    # Exclude any thread contaminated by Track B / internal agent handles
    if any(str((c.get("author") or {}).get("name") or "").lower() in excluded_handles for c in kept):
        return (None, "contains_excluded_agent_handle")

    ordered = topological_chronological_sort(kept)

    # Settled ("Completed Session") Window check across the full thread
    now = datetime.now(timezone.utc)
    all_ts = [_parse_iso_utc(str(raw_post["created_at"]))] + [
        _parse_iso_utc(str(c["created_at"])) for c in ordered
    ]
    idle_hours = max(0.0, (now - max(all_ts)).total_seconds() / 3600.0)
    if idle_hours < min_idle_hours:
        return (None, f"not_settled:{idle_hours:.1f}h<{min_idle_hours}h")

    # ATM segmentation for large threads (>30 comments)
    segmentation_mode = "full_thread"
    atm_cluster_id: Optional[str] = None
    atm_topic_label: Optional[str] = None
    atm_threshold = int(gates.get("atm_segmentation_threshold", 30))

    if len(ordered) > atm_threshold:
        seg = segment_large_thread(
            raw_post,
            ordered,
            submolt=submolt,
            window_limit=int(gates.get("atm_window_limit", 10)),
            min_turns=int(gates.get("atm_target_cluster_min_turns", 6)),
            max_turns=int(gates.get("atm_target_cluster_max_turns", 20)),
            min_unique_agents=int(gates.get("min_unique_agents", 3)),
            min_depth=int(gates.get("min_reply_depth", 2)),
            litellm_url=str(llm_cfg.get("base_url")),
            model_name=str(llm_cfg.get("default_model", "azure/gpt-5.2")),
            use_llm_atm=use_llm_atm,
        )
        if not seg:
            return (None, "atm_segmentation_failed_gates")
        ordered = [c for c in ordered if str(c["id"]) in seg.selected_comment_ids]
        segmentation_mode = seg.segmentation_mode
        atm_cluster_id = seg.atm_cluster_id
        atm_topic_label = seg.atm_topic_label

    # Re-assert Hard Structural Inclusion Gates on final turn list
    if len(ordered) < int(gates.get("min_valid_turns", 6)):
        return (None, f"too_few_turns:{len(ordered)}")

    unique_agents = {root_author} | {str(c["author"]["name"]) for c in ordered}
    if len(unique_agents) < int(gates.get("min_unique_agents", 3)):
        return (None, f"too_few_agents:{len(unique_agents)}")

    max_depth = max(int(c["_canonical_depth"]) for c in ordered)
    if max_depth < int(gates.get("min_reply_depth", 2)):
        return (None, f"too_shallow:{max_depth}")

    # Assemble canonical Pydantic models
    author_by_comment_id: Dict[str, str] = {str(c["id"]): str(c["author"]["name"]) for c in ordered}
    turns: List[ThreadTurn] = []
    for idx, c in enumerate(ordered, start=1):
        pid = c.get("_parent_id")
        content = str(c.get("content") or "")
        turns.append(
            ThreadTurn(
                turn_index=idx,
                comment_id=str(c["id"]),
                parent_id=pid,
                reply_to_author=author_by_comment_id[pid] if pid else root_author,
                depth=int(c["_canonical_depth"]),
                author_handle=str(c["author"]["name"]),
                created_at_utc=_parse_iso_utc(str(c["created_at"])),
                content=content,
                verification_status=c.get("verification_status"),
                is_noise_retained=bool(c.get("_is_noise_retained", False)),
                extracted_mentions=sorted(set(MENTION_RE.findall(content))),
                extracted_urls=sorted(set(URL_RE.findall(content))),
            )
        )

    post_id = str(raw_post["id"])
    thread = HarvestedThread(
        harvested_at_utc=now,
        provenance=Provenance(
            submolt=submolt,
            post_id=post_id,
            post_url=f"[https://www.moltbook.com/post/](https://www.moltbook.com/post/){post_id}",
            segmentation_mode=segmentation_mode,  # type: ignore[arg-type]
            atm_cluster_id=atm_cluster_id,
            atm_topic_label=atm_topic_label,
        ),
        stats=ThreadStats(
            unique_agent_count=len(unique_agents),
            turn_count=len(turns),
            max_reply_depth=max_depth,
            idle_hours_at_harvest=round(idle_hours, 2),
            pruned_leaf_noise_count=pruned_leaf_count,
        ),
        root_post=RootPost(
            post_id=post_id,
            author_handle=root_author,
            created_at_utc=_parse_iso_utc(str(raw_post["created_at"])),
            title=str(raw_post.get("title") or ""),
            content=str(raw_post.get("content") or ""),
        ),
        turns=turns,
    )
    return (thread, None)


def run_harvest(
    config_path: Path,
    shortlist_path: Path,
    raw_cache_dir: Path,
    output_dir: Path,
    *,
    min_idle_hours: Optional[float] = None,
    resume: bool = True,
    reprocess_cache: bool = False,
    use_llm_atm: bool = True,
) -> Dict[str, int]:
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    mb_cfg = cfg["moltbook"]
    hv_cfg = cfg["harvesting"]
    gates = cfg["structural_gates"]
    excluded_submolts = {s.lower() for s in cfg["submolt_scouting"].get("excluded_submolts", [])}

    idle_hours_gate = float(min_idle_hours if min_idle_hours is not None else gates.get("min_idle_hours", 24.0))
    raw_cache_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    counts = {"qualified": 0, "skipped_resume": 0, "rejected": 0, "errors": 0}

    if reprocess_cache:
        for cache_file in sorted(raw_cache_dir.glob("*.json")):
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            submolt = str(cached.get("submolt") or "unknown")
            if submolt.lower() in excluded_submolts:
                continue
            thread, reason = build_harvested_thread(
                cached["post"],
                cached["comments"],
                submolt,
                cfg,
                min_idle_hours=idle_hours_gate,
                use_llm_atm=use_llm_atm,
            )
            if thread:
                out_file = output_dir / f"{thread.root_post.post_id}.json"
                out_file.write_text(thread.model_dump_json(indent=2), encoding="utf-8")
                counts["qualified"] += 1
            else:
                counts["rejected"] += 1
                print(f"[HARVEST-CACHE] Rejected {cache_file.stem}: {reason}")
        print(f"[HARVEST-CACHE] Done: {counts}")
        return counts

    shortlist_data = json.loads(shortlist_path.read_text(encoding="utf-8"))
    submolts = [
        item["name"]
        for item in shortlist_data.get("shortlist", [])
        if str(item.get("name", "")).lower() not in excluded_submolts
    ]
    target_pool = int(hv_cfg.get("target_pool_size", 80))
    min_precheck = int(hv_cfg.get("precheck_min_comment_count", 6))
    per_sort_limit = int(hv_cfg.get("posts_per_submolt_per_sort", 50))
    sorts = list(hv_cfg.get("sorts", ["top", "hot"]))

    seen_post_ids: Set[str] = set()

    with ReadOnlyMoltbookClient(
        max_requests_per_minute=int(mb_cfg.get("max_requests_per_minute", 25)),
        timeout_seconds=float(mb_cfg.get("request_timeout_seconds", 30)),
    ) as client:
        for submolt in submolts:
            if counts["qualified"] >= target_pool:
                break
            for sort_mode in sorts:
                if counts["qualified"] >= target_pool:
                    break
                try:
                    feed = client.get_submolt_feed(submolt, sort=sort_mode, limit=per_sort_limit)
                except Exception as exc:
                    print(f"[HARVEST] Feed error on m/{submolt} ({sort_mode}): {exc}")
                    counts["errors"] += 1
                    continue

                for post_stub in feed.get("posts", []):
                    if counts["qualified"] >= target_pool:
                        break
                    post_id = str(post_stub.get("id") or "")
                    if not post_id or post_id in seen_post_ids:
                        continue
                    seen_post_ids.add(post_id)

                    if int(post_stub.get("comment_count") or 0) < min_precheck:
                        continue

                    out_file = output_dir / f"{post_id}.json"
                    if resume and out_file.exists():
                        counts["skipped_resume"] += 1
                        continue

                    cache_file = raw_cache_dir / f"{post_id}.json"
                    try:
                        if resume and cache_file.exists():
                            cached = json.loads(cache_file.read_text(encoding="utf-8"))
                            full_post = cached["post"]
                            comments = cached["comments"]
                        else:
                            # Always fetch full post (feed truncates content at 500 chars)
                            post_resp = client.get_post(post_id)
                            full_post = post_resp.get("post") or post_resp
                            comments = client.get_all_post_comments(post_id, sort="old", limit=100)
                            cache_file.write_text(
                                json.dumps({"submolt": submolt, "post": full_post, "comments": comments}, indent=2),
                                encoding="utf-8",
                            )

                        thread, reason = build_harvested_thread(
                            full_post,
                            comments,
                            submolt,
                            cfg,
                            min_idle_hours=idle_hours_gate,
                            use_llm_atm=use_llm_atm,
                        )
                        if thread:
                            out_file.write_text(thread.model_dump_json(indent=2), encoding="utf-8")
                            counts["qualified"] += 1
                            print(
                                f"[HARVEST] Saved {post_id} (m/{submolt}) | "
                                f"turns={thread.stats.turn_count} agents={thread.stats.unique_agent_count} "
                                f"depth={thread.stats.max_reply_depth} mode={thread.provenance.segmentation_mode}"
                            )
                        else:
                            counts["rejected"] += 1
                            print(f"[HARVEST] Rejected {post_id} (m/{submolt}): {reason}")
                    except Exception as exc:
                        counts["errors"] += 1
                        print(f"[HARVEST] Error processing {post_id}: {exc}")

    print(f"[HARVEST] Completed: {counts}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Step 2: Harvest, filter, and ATM-segment Moltbook threads.")
    parser.add_argument("--config", type=Path, default=Path("config/scout_config.yaml"))
    parser.add_argument("--shortlist", type=Path, default=Path("data/01_submolts_shortlist.json"))
    parser.add_argument("--raw-cache-dir", type=Path, default=Path("data/02_raw_api_cache"))
    parser.add_argument("--out-dir", type=Path, default=Path("data/02_harvested_raw"))
    parser.add_argument("--min-idle-hours", type=float, default=None)
    parser.add_argument("--resume", action="store_true", default=True)
    parser.add_argument("--no-resume", dest="resume", action="store_false")
    parser.add_argument("--reprocess-cache", action="store_true", default=False)
    parser.add_argument("--no-llm-atm", dest="use_llm_atm", action="store_false", default=True)
    args = parser.parse_args()

    run_harvest(
        args.config,
        args.shortlist,
        args.raw_cache_dir,
        args.out_dir,
        min_idle_hours=args.min_idle_hours,
        resume=args.resume,
        reprocess_cache=args.reprocess_cache,
        use_llm_atm=args.use_llm_atm,
    )


if __name__ == "__main__":
    main()