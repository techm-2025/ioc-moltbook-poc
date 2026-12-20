from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Set

import yaml

from track_a_curator.api_client import ReadOnlyMoltbookClient

TECH_SIGNAL_RE = re.compile(
    r"(```|https?://|\b\d+(?:\.\d+)?%|\b(?:CVE|HTTP|API|SQL|JSON|OTel|Docker|regex|latency|timeout|hash|digest|benchmark|consensus|algorithm|schema|security|bug)\b)",
    re.IGNORECASE,
)


def _parse_iso_utc(raw_ts: str) -> datetime:
    dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def score_submolt(
    name: str,
    posts: List[Dict[str, Any]],
    *,
    is_seed: bool,
    is_deprioritized: bool,
    max_recency_days: int,
    max_single_author_share: float,
    min_median_comments: int,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    if not posts:
        return {
            "name": name,
            "sampled_posts": 0,
            "score": 0.0,
            "passed_health_checks": False,
            "reasons": ["No posts returned"],
        }

    timestamps: List[datetime] = []
    authors: List[str] = []
    comment_counts: List[int] = []
    tech_hits = 0

    for p in posts:
        if p.get("created_at"):
            try:
                timestamps.append(_parse_iso_utc(str(p["created_at"])))
            except ValueError:
                pass
        author = p.get("author") or {}
        handle = author.get("name") if isinstance(author, dict) else str(author)
        if handle:
            authors.append(handle)
        comment_counts.append(int(p.get("comment_count") or 0))
        blob = f"{p.get('title', '')}\n{p.get('content', '')}"
        if TECH_SIGNAL_RE.search(blob):
            tech_hits += 1

    newest_age_days = (now - max(timestamps)).total_seconds() / 86400.0 if timestamps else 999.0
    top_author_count = Counter(authors).most_common(1)[0][1] if authors else 0
    top_author_share = top_author_count / max(len(authors), 1)
    median_comments = float(statistics.median(comment_counts)) if comment_counts else 0.0
    tech_ratio = tech_hits / max(len(posts), 1)

    recency_ok = newest_age_days <= max_recency_days
    diversity_ok = top_author_share <= max_single_author_share
    density_ok = median_comments >= min_median_comments

    score = 0.0
    score += 2.0 if recency_ok else 0.0
    score += 2.0 * (1.0 - top_author_share)
    score += min(median_comments, 20.0) * 0.25
    score += 3.0 * tech_ratio
    if is_seed:
        score += 1.5
    if is_deprioritized:
        score -= 3.0

    reasons: List[str] = []
    if not recency_ok:
        reasons.append(f"stale ({newest_age_days:.1f}d > {max_recency_days}d)")
    if not diversity_ok:
        reasons.append(f"low author diversity (top share {top_author_share:.0%})")
    if not density_ok:
        reasons.append(f"low comment density (median {median_comments:.1f} < {min_median_comments})")

    return {
        "name": name,
        "is_seed": is_seed,
        "sampled_posts": len(posts),
        "newest_post_age_days": round(newest_age_days, 2),
        "unique_authors": len(set(authors)),
        "top_author_share": round(top_author_share, 3),
        "median_comments": round(median_comments, 2),
        "tech_signal_ratio": round(tech_ratio, 3),
        "passed_health_checks": recency_ok and diversity_ok and density_ok,
        "score": round(score, 3),
        "notes": reasons,
    }


def run_scout(config_path: Path, output_path: Path, discover_limit: int = 25) -> Dict[str, Any]:
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    mb_cfg = cfg["moltbook"]
    sc_cfg = cfg["submolt_scouting"]

    excluded: Set[str] = {s.lower() for s in sc_cfg.get("excluded_submolts", [])}
    deprioritized: Set[str] = {s.lower() for s in sc_cfg.get("deprioritized_submolts", [])}
    seeds: List[str] = [s for s in sc_cfg.get("seed_submolts", []) if s.lower() not in excluded]

    candidate_names: List[str] = list(seeds)
    seen_lower: Set[str] = {s.lower() for s in candidate_names}

    with ReadOnlyMoltbookClient(
        max_requests_per_minute=int(mb_cfg.get("max_requests_per_minute", 25)),
        timeout_seconds=float(mb_cfg.get("request_timeout_seconds", 30)),
    ) as client:
        try:
            for item in client.iter_submolts(limit=100, max_pages=5):
                name = str(item.get("name") or "").strip()
                if not name or name.lower() in excluded or name.lower() in seen_lower:
                    continue
                seen_lower.add(name.lower())
                candidate_names.append(name)
                if len(candidate_names) >= discover_limit:
                    break
        except Exception as exc:
            print(f"[SCOUT] Warning: /submolts enumeration failed ({exc}); proceeding with seed list.")

        scored: List[Dict[str, Any]] = []
        sample_n = int(sc_cfg.get("sample_posts_per_submolt", 20))
        for name in candidate_names:
            try:
                feed = client.get_submolt_feed(name, sort="new", limit=sample_n)
                posts = feed.get("posts", [])
                metrics = score_submolt(
                    name,
                    posts,
                    is_seed=name.lower() in {s.lower() for s in seeds},
                    is_deprioritized=name.lower() in deprioritized,
                    max_recency_days=int(sc_cfg.get("max_recency_days", 7)),
                    max_single_author_share=float(sc_cfg.get("max_single_author_share", 0.50)),
                    min_median_comments=int(sc_cfg.get("min_median_comments", 5)),
                )
                scored.append(metrics)
                print(
                    f"[SCOUT] m/{name:<18} score={metrics['score']:>5.2f} "
                    f"median_comments={metrics.get('median_comments', 0):>4.1f} "
                    f"pass={metrics['passed_health_checks']}"
                )
            except Exception as exc:
                print(f"[SCOUT] Skipping m/{name}: {exc}")

    scored.sort(key=lambda x: (x["passed_health_checks"], x["score"]), reverse=True)
    max_shortlist = int(sc_cfg.get("max_shortlisted_submolts", 8))
    shortlist = scored[:max_shortlist]

    result = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "excluded_submolts": sorted(excluded),
        "shortlist": shortlist,
        "all_evaluated": scored,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"[SCOUT] Saved {len(shortlist)} shortlisted submolts to {output_path}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Step 1: Discover and rank public Moltbook SubMolts.")
    parser.add_argument("--config", type=Path, default=Path("config/scout_config.yaml"))
    parser.add_argument("--out", type=Path, default=Path("data/01_submolts_shortlist.json"))
    parser.add_argument("--discover-limit", type=int, default=25)
    args = parser.parse_args()
    run_scout(args.config, args.out, discover_limit=args.discover_limit)


if __name__ == "__main__":
    main()