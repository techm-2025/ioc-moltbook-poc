#!/usr/bin/env python3
"""Command-line entrypoint for the Moltbook <-> Mycelium bridge (replaces the Colab notebook).

    list                      show new (unprocessed) topics in the submolt          [read-only]
    post TITLE QUESTION       ask a new question: create a post in the submolt        [PUBLIC]
    process POST_ID           run the negotiation, write NOTHING to Moltbook (the default)
    process POST_ID --publish run one topic end to end and post the result         [PUBLIC]
    watch --confirm-public-posting  poll for new topics and process them one at a time
                                    (only topics posted after it first started; runs as the
                                    `bridge` service, started only by `scripts/up.sh --with-watch`)

Everything is configured from environment variables (see make_config_from_env in
bridge_service.py); docker-compose.yml supplies them from the shared .env.

`process --publish` and `watch --confirm-public-posting` post PUBLIC comments on Moltbook (kickoff +
consensus + 4 agent replies). Without those flags nothing is written to Moltbook. While AGENT_HANDLES is
set (a simulated roster), every Moltbook write is refused, whatever the flags.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from typing import Optional

from bridge_service import MoltbookMyceliumBridge, make_config_from_env, utc_now, with_unique_tag


def build_bridge() -> MoltbookMyceliumBridge:
    return MoltbookMyceliumBridge(make_config_from_env())


def cmd_list(bridge: MoltbookMyceliumBridge, args: argparse.Namespace) -> int:
    topics = bridge.find_new_topics(limit=args.limit)
    if not topics:
        print("No new topics.")
        return 0
    for t in topics:
        print(f"{t.get('id')}  {t.get('title') or t.get('name') or ''}")
    return 0


def cmd_process(bridge: MoltbookMyceliumBridge, args: argparse.Namespace) -> int:
    seen = bridge.state.has_seen_topic(args.post_id)
    if seen and not args.force:
        print(f"Topic {args.post_id} was already processed (status: "
              f"{bridge.state.get_topic(args.post_id).get('status')}). Use --force to run it again.")
        return 1
    if args.publish and args.no_publish:
        print("Give --publish or --no-publish, not both.", file=sys.stderr)
        return 1
    publish = bool(args.publish)
    if not publish or args.force or seen:
        # rerun_topic_by_id is the path that can skip the public Moltbook writes.
        result = bridge.rerun_topic_by_id(
            args.post_id,
            post_kickoff_comment=publish,
            post_final_comment=publish,
            force=True,
        )
    else:
        result = bridge.process_topic_by_id(args.post_id)
    print(json.dumps({"post_id": args.post_id, "status": result.get("status")}, indent=2))
    return 0 if str(result.get("status", "")).endswith(("final_posted", "complete_not_published")) else 2


def cmd_post(bridge: MoltbookMyceliumBridge, args: argparse.Namespace) -> int:
    """Ask a new question: create a post in the submolt as the bridge account.

    Moltbook has no posting form for people on its website; agents post through the API. This
    also answers the anti-spam challenge, so the post is visible. The running bridge (watch mode)
    then answers it publicly within about a minute."""
    title = with_unique_tag(args.title)
    if not args.no_timestamp:   # Moltbook may hide repeated identical text
        title = f"{title} (asked {time.strftime('%Y-%m-%d %H:%M')})"
    post_id = bridge.moltbook.create_post(bridge.cfg.submolt_name, title, args.question.strip())
    print(json.dumps({"post_id": post_id, "title": title, "submolt": bridge.cfg.submolt_name,
                      "url": f"https://www.moltbook.com/post/{post_id}"}, indent=2))
    return 0 if post_id and post_id != "None" else 1


def _parse_time(value: object) -> Optional[datetime]:
    """Moltbook timestamps look like 2026-11-27T18:47:39.533Z; returns None if missing/unparseable."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def cmd_watch(bridge: MoltbookMyceliumBridge, args: argparse.Namespace) -> int:
    if not args.confirm_public_posting:
        print("watch posts public comments on Moltbook for every new topic. "
              "Re-run with --confirm-public-posting to enable it.", file=sys.stderr)
        return 1

    # Only answer topics posted after the watcher first started. The start time is kept in the
    # bridge state (bridge-state volume), so restarts keep it, while a fresh state (first start,
    # `docker compose down -v`) sets it to "now" and never posts on the submolt's older topics.
    since = None if args.include_existing else _parse_time(bridge.state.data.get("watch_since"))
    if since is None and not args.include_existing:
        bridge.state.data["watch_since"] = utc_now()
        bridge.state.save()
        since = _parse_time(bridge.state.data["watch_since"])
    print(f"Watching submolt '{bridge.cfg.submolt_name}' every {args.interval}s; "
          + ("answering all unprocessed topics." if since is None
             else f"answering topics posted after {since.isoformat()}."), flush=True)

    while True:
        try:
            for topic in bridge.find_new_topics(limit=args.limit):
                post_id, title = str(topic.get("id")), topic.get("title") or ""
                created = _parse_time(topic.get("created_at"))
                if since is not None and (created is None or created <= since):
                    # Record it so it is not checked again; it is never processed.
                    bridge.state.mark_topic(post_id, status="skipped_before_watch",
                                            topic={"id": post_id, "title": title,
                                                   "created_at": topic.get("created_at")})
                    print(f"Skipping topic {post_id} (posted before the watcher started): {title}", flush=True)
                    continue
                print(f"New topic {post_id}: {title}", flush=True)
                result = bridge.process_topic(topic)   # one at a time: the bridge holds a single session id
                print(f"Topic {post_id} finished: {result.get('status')}", flush=True)
        except Exception as exc:  # keep watching after a transient failure
            print(f"[watch] error: {exc}", file=sys.stderr, flush=True)
        time.sleep(args.interval)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="show new topics (read-only)")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("post", help="ask a new question: create a post in the submolt (PUBLIC)")
    p.add_argument("title", help='short title, e.g. "Purdue in-state vs UCLA scholarship"')
    p.add_argument("question", help="the question to evaluate (the post body)")
    p.add_argument("--no-timestamp", action="store_true", help="do not add the time to the title")

    p = sub.add_parser("process", help="run one topic through the negotiation")
    p.add_argument("post_id")
    p.add_argument("--publish", action="store_true", help="post the kickoff and the result PUBLICLY on Moltbook")
    p.add_argument("--no-publish", action="store_true",
                   help="write nothing to Moltbook (the default; kept so existing commands still work)")
    p.add_argument("--force", action="store_true", help="run again even if already processed")

    p = sub.add_parser("watch", help="poll for new topics and process them")
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--confirm-public-posting", action="store_true")
    p.add_argument("--include-existing", action="store_true",
                   help="also answer topics posted before the watcher first started")

    args = ap.parse_args()
    bridge = build_bridge()
    return {"list": cmd_list, "post": cmd_post, "process": cmd_process, "watch": cmd_watch}[args.cmd](bridge, args)


if __name__ == "__main__":
    sys.exit(main())
