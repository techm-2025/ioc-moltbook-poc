#!/usr/bin/env python3
"""Replay a recorded run into SCOPE as a new session, without calling a model.

The direct stack's version of MAS-Lab's `mas-lab telemetry push`: a run is recorded once and can be sent to
SCOPE again, "as if it were happening now", to re-test SCOPE (detectors, cost, ACCORD/CONCORD metrics) for free.

Sources
  traces/<session>/            the span recording of a run (span_recorder.py; OBSERVE_RECORD_DIR, on by default
                               in docker-compose.yml): bridge.jsonl + one <agent>.jsonl per agent
  file.jsonl ...               any OTLP/JSON lines ({"resourceSpans": [...]}, ids in hex)
  --from-clickhouse <session>  a session SCOPE already stored, read from its ClickHouse (`docker exec`), for runs
                               made before the recorder existed. Attribute values come back as text, as SCOPE
                               stores them.

What a replay changes
  * session.id: same "<app>_" prefix, new UUID; every trace id and span id: new random ids. Every string
    attribute that names one of the old ids (the [scope-session: ...] markers in prompts, ioa_observe.agent.span_id)
    is rewritten too, so parent/child links and the agents' nesting under the bridge's phases survive.
  * timestamps: shifted so the run ends now. Epoch-second attributes named `*_at` / `*_time` (session.started_at,
    ioa_start_time, which SCOPE lists the session by, agent_chain_start_time) move with them, as numbers or text,
    and so do epoch times written inside text that fall within the run (the ACCORD lock record's timing and the
    CONCORD run record's phase marks, which SCOPE reads the protocols' token windows from).
  * session.end is sent last, after the other spans landed, because SCOPE starts analysing on session.end.
  * --app-name files the replay under another SCOPE application (service.name, application.id, session prefix).

Examples (from phase3-ioc-protocol/direct, SCOPE's collector on localhost:4318):
  python scripts/replay_to_scope.py traces/moltbook-direct-poc_713d5d3b-... --dry-run
  python scripts/replay_to_scope.py traces/moltbook-direct-poc_713d5d3b-...
  python scripts/replay_to_scope.py --from-clickhouse 713d5d3b-4041-4a53-b6c2-c6c388f32e83 --save traces/
  python scripts/replay_to_scope.py traces/<session> --app-name moltbook-direct-replay

Standard library only.
"""
from __future__ import annotations

import argparse
import calendar
import copy
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

SESSION_END = "session.end"
APP_KEYS = ("service.name", "application.id", "application_id")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
NS = 1_000_000_000
TIME_KEY = re.compile(r"(_at|_time)$")
# A standalone epoch-seconds number inside text (JSON in a span's input/output). It is moved only when it falls within
# the recorded run's own time range (Rewriter.text_window), so counts and ids that merely look like one stay as they are.
TEXT_TIME = re.compile(r"(?<![\w.])(1\d{9})(\.\d+)?(?![\w.])")

# One span with what it needs to be re-sent: (resource, scope, span), each an OTLP/JSON dict.
Item = Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]


# ----------------------------------------------------------------------------------------------- reading
def _files(paths: Iterable[str]) -> List[str]:
    out: List[str] = []
    for path in paths:
        if os.path.isdir(path):
            out += sorted(os.path.join(path, n) for n in os.listdir(path) if n.endswith(".jsonl"))
        else:
            out.append(path)
    return out


def flatten(request: Dict[str, Any]) -> List[Item]:
    items: List[Item] = []
    for rs in request.get("resourceSpans") or []:
        resource = rs.get("resource") or {}
        for ss in rs.get("scopeSpans") or []:
            scope = ss.get("scope") or {}
            for span in ss.get("spans") or []:
                items.append((resource, scope, span))
    return items


def read_recording(paths: Iterable[str]) -> List[Item]:
    items: List[Item] = []
    for path in _files(paths):
        with open(path, encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    items += flatten(json.loads(line))
                except json.JSONDecodeError as exc:
                    print(f"WARN: {path}:{n} skipped ({exc})", file=sys.stderr)
    return items


def _ch_ns(text: str) -> int:
    """ClickHouse DateTime64(9) text ('2026-12-09 07:41:34.817217607', UTC) -> unix ns."""
    whole, _, frac = text.partition(".")
    seconds = calendar.timegm(datetime.strptime(whole, "%Y-%m-%d %H:%M:%S").timetuple())
    return seconds * NS + int((frac + "000000000")[:9])


def _kv(mapping: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"key": k, "value": {"stringValue": str(v)}} for k, v in (mapping or {}).items()]


_KINDS = {"Unspecified": 0, "Internal": 1, "Server": 2, "Client": 3, "Producer": 4, "Consumer": 5}
_STATUS = {"Unset": 0, "Ok": 1, "Error": 2}


def row_to_item(row: Dict[str, Any]) -> Item:
    """One otel_traces row (SCOPE's ClickHouse, ClickHouse exporter schema) as an OTLP/JSON span."""
    start = _ch_ns(row["Timestamp"])
    kind = str(row.get("SpanKind") or "").replace("SPAN_KIND_", "").title()
    status = str(row.get("StatusCode") or "").replace("STATUS_CODE_", "").title()
    span: Dict[str, Any] = {
        "traceId": row["TraceId"],
        "spanId": row["SpanId"],
        "name": row["SpanName"],
        "kind": _KINDS.get(kind, 1),
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(start + int(row.get("Duration") or 0)),
        "attributes": _kv(row.get("SpanAttributes")),
        "status": {"code": _STATUS.get(status, 0), **({"message": row["StatusMessage"]} if row.get("StatusMessage") else {})},
    }
    if row.get("ParentSpanId"):
        span["parentSpanId"] = row["ParentSpanId"]
    if row.get("TraceState"):
        span["traceState"] = row["TraceState"]
    events = []
    for ts, name, attrs in zip(row.get("Events.Timestamp") or [], row.get("Events.Name") or [], row.get("Events.Attributes") or []):
        events.append({"timeUnixNano": str(_ch_ns(ts)), "name": name, "attributes": _kv(attrs)})
    if events:
        span["events"] = events
    links = []
    for tid, sid, state, attrs in zip(row.get("Links.TraceId") or [], row.get("Links.SpanId") or [],
                                      row.get("Links.TraceState") or [], row.get("Links.Attributes") or []):
        links.append({"traceId": tid, "spanId": sid, **({"traceState": state} if state else {}), "attributes": _kv(attrs)})
    if links:
        span["links"] = links
    resource = {"attributes": _kv(row.get("ResourceAttributes"))}
    scope = {"name": row.get("ScopeName") or "", **({"version": row["ScopeVersion"]} if row.get("ScopeVersion") else {})}
    return resource, scope, span


def read_clickhouse(session: str, container: str) -> List[Item]:
    m = UUID_RE.search(session)
    if not m:
        sys.exit(f"--from-clickhouse wants a session UUID (as in SCOPE's URLs), got {session!r}")
    query = (f"SELECT * FROM otel_traces WHERE session_id = '{m.group(0)}' "
             "ORDER BY Timestamp FORMAT JSONEachRow")
    cmd = ["docker", "exec", container, "sh", "-c",
           'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --query "$0"', query]
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8").stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"could not read session {m.group(0)} from ClickHouse ({container}): {getattr(exc, 'stderr', '') or exc}")
    return [row_to_item(json.loads(line)) for line in out.splitlines() if line.strip()]


# ----------------------------------------------------------------------------------------------- rewriting
def attr(span: Dict[str, Any], key: str) -> Optional[str]:
    for kv in span.get("attributes") or []:
        if kv.get("key") == key:
            value = kv.get("value") or {}
            return next((str(v) for v in value.values()), None)
    return None


def _new_hex(nbytes: int) -> str:
    value = os.urandom(nbytes).hex()
    return value if int(value, 16) else _new_hex(nbytes)


class Rewriter:
    """Maps every old id to a new one and shifts every time by `delta_ns`."""

    def __init__(self, items: List[Item], app_name: Optional[str] = None, now_ns: Optional[int] = None) -> None:
        self.app_name = app_name
        self.map: Dict[str, str] = {}
        self.sessions: Dict[str, str] = {}
        old_apps = set()
        for resource, _scope, span in items:
            self.map.setdefault(span["traceId"], _new_hex(16))
            self.map.setdefault(span["spanId"], _new_hex(8))
            for key in APP_KEYS:
                for value in (attr(span, key), attr(resource, key)):
                    if value:
                        old_apps.add(value)
            session = attr(span, "session.id")
            if session and session not in self.sessions:
                self.sessions[session] = self._new_session(session)
        for old, new in self.sessions.items():
            self.map[old] = new
            old_uuid, new_uuid = UUID_RE.search(old), UUID_RE.search(new)
            if old_uuid and new_uuid:
                self.map[old_uuid.group(0)] = new_uuid.group(0)
        if app_name:
            for old in old_apps:
                self.map.setdefault(old, app_name)
        # longest first, so a full session id wins over the UUID inside it
        self._pattern = re.compile("|".join(re.escape(k) for k in sorted(self.map, key=len, reverse=True))) if self.map else None
        ends = [int(s.get("endTimeUnixNano") or s.get("startTimeUnixNano") or 0) for _r, _s, s in items]
        now_ns = now_ns if now_ns is not None else time.time_ns()
        self.delta_ns = now_ns - max(ends) if ends else 0
        starts = [int(s.get("startTimeUnixNano") or 0) for _r, _s, s in items if s.get("startTimeUnixNano")]
        # epoch seconds written inside text are moved when they fall in the run's time range, with an hour's margin
        self.text_window = ((min(starts) / NS - 3600, max(ends) / NS + 3600) if starts and ends else (0.0, 0.0))

    def _new_session(self, old: str) -> str:
        prefix, sep, _rest = old.rpartition("_")
        if self.app_name and sep:
            prefix = self.app_name
        return f"{prefix}{sep}{uuid.uuid4()}"

    def text(self, value: str) -> str:
        if self._pattern:
            value = self._pattern.sub(lambda m: self.map[m.group(0)], value)
        return TEXT_TIME.sub(self._text_time, value)

    def _text_time(self, m: "re.Match[str]") -> str:
        """An epoch time written in text: the ACCORD lock record's `"timing": {"started_at", "locked_at"}`, the CONCORD
        run record's phase `marks` ([[time, phase], ...]) and `seen` times. SCOPE reads the ACCORD cost window and
        CONCORD's per-phase token split from them, so they have to move with the spans."""
        lo, hi = self.text_window
        number = float(m.group(0))
        if not lo <= number <= hi:
            return m.group(0)
        shifted = number + self.delta_ns / NS
        return repr(shifted) if m.group(2) else str(int(round(shifted)))

    def _time(self, value: Any) -> str:
        return str(int(value) + self.delta_ns)

    def _epoch(self, key: str, raw: Any) -> Optional[str]:
        """`raw` moved by the replay's shift when `key` names a time (`*_at`, `*_time`: session.started_at,
        ioa_start_time, agent_chain_start_time...) and `raw` is epoch seconds; else None. SCOPE dates a session
        by its `ioa_start_time`, so a replay that left it alone was listed at the original run's time."""
        if not TIME_KEY.search(key):
            return None
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        if not 1e9 < number < 1e11:
            return None
        shifted = number + self.delta_ns / NS
        return str(int(shifted)) if re.fullmatch(r"-?\d+", str(raw).strip()) else repr(shifted)

    def _value(self, key: str, value: Dict[str, Any]) -> Dict[str, Any]:
        if "stringValue" in value:  # recordings read back from ClickHouse carry every value as text
            text = value["stringValue"]
            moved = self._epoch(key, text)
            if moved is not None:
                return {"stringValue": moved}
            if re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", text):  # a bare number under a key that is not a time (a token count)
                return {"stringValue": text}
            return {"stringValue": self.text(text)}
        if "doubleValue" in value or "intValue" in value:
            moved = self._epoch(key, value.get("doubleValue", value.get("intValue")))
            if moved is not None:
                return {"doubleValue": float(moved)} if "doubleValue" in value else {"intValue": moved}
        if "arrayValue" in value:
            return {"arrayValue": {"values": [self._value(key, v) for v in value["arrayValue"].get("values") or []]}}
        return value

    def attributes(self, attrs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{"key": kv["key"], "value": self._value(kv["key"], kv.get("value") or {})} for kv in attrs or []]

    def span(self, span: Dict[str, Any]) -> Dict[str, Any]:
        out = copy.deepcopy(span)
        for key in ("traceId", "spanId", "parentSpanId"):
            if out.get(key):
                out[key] = self.map.get(out[key], out[key])
        for key in ("startTimeUnixNano", "endTimeUnixNano"):
            if out.get(key):
                out[key] = self._time(out[key])
        out["attributes"] = self.attributes(out.get("attributes"))
        for event in out.get("events") or []:
            if event.get("timeUnixNano"):
                event["timeUnixNano"] = self._time(event["timeUnixNano"])
            event["attributes"] = self.attributes(event.get("attributes"))
        for link in out.get("links") or []:
            link["traceId"] = self.map.get(link.get("traceId", ""), link.get("traceId"))
            link["spanId"] = self.map.get(link.get("spanId", ""), link.get("spanId"))
            link["attributes"] = self.attributes(link.get("attributes"))
        if out.get("status", {}).get("message"):
            out["status"]["message"] = self.text(out["status"]["message"])
        return out

    def resource(self, resource: Dict[str, Any]) -> Dict[str, Any]:
        out = copy.deepcopy(resource)
        out["attributes"] = self.attributes(out.get("attributes"))
        return out

    def items(self, items: List[Item]) -> List[Item]:
        return [(self.resource(r), copy.deepcopy(s), self.span(sp)) for r, s, sp in items]


def to_requests(items: List[Item], batch: int) -> List[Dict[str, Any]]:
    """Group spans back into OTLP requests of at most `batch` spans, by resource and scope."""
    requests: List[Dict[str, Any]] = []
    for start in range(0, len(items), batch):
        groups: Dict[str, Dict[str, Any]] = {}
        for resource, scope, span in items[start:start + batch]:
            key = json.dumps([resource, scope], sort_keys=True)
            if key not in groups:
                groups[key] = {"resource": resource, "scopeSpans": [{"scope": scope, "spans": []}]}
            groups[key]["scopeSpans"][0]["spans"].append(span)
        requests.append({"resourceSpans": list(groups.values())})
    return requests


# ----------------------------------------------------------------------------------------------- sending
def post(endpoint: str, request: Dict[str, Any]) -> None:
    body = json.dumps(request, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint.rstrip("/") + "/v1/traces", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"collector answered {resp.status}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", help="recorded session folder(s) or OTLP/JSON .jsonl file(s)")
    ap.add_argument("--from-clickhouse", metavar="SESSION", help="read a session SCOPE already stored instead")
    ap.add_argument("--clickhouse-container", default="scope-compose-clickhouse-1")
    ap.add_argument("--endpoint", default=os.getenv("REPLAY_OTLP_ENDPOINT") or "http://localhost:4318",
                    help="OTLP/HTTP collector (default http://localhost:4318, SCOPE's compose collector)")
    ap.add_argument("--app-name", help="file the replay under this SCOPE application")
    ap.add_argument("--batch", type=int, default=100, help="spans per request")
    ap.add_argument("--settle", type=float, default=3.0, help="seconds to wait before sending session.end")
    ap.add_argument("--save", metavar="DIR", help="also write the source spans to DIR/<session>/scope.jsonl "
                                                   "(use with --from-clickhouse to keep a recording)")
    ap.add_argument("--out", metavar="FILE", help="write the rewritten spans here (OTLP/JSON lines)")
    ap.add_argument("--dry-run", action="store_true", help="rewrite and report, send nothing")
    args = ap.parse_args(argv)

    if bool(args.paths) == bool(args.from_clickhouse):
        ap.error("give recorded paths or --from-clickhouse, not both")
    items = read_clickhouse(args.from_clickhouse, args.clickhouse_container) if args.from_clickhouse else read_recording(args.paths)
    if not items:
        print("nothing to replay: no spans found", file=sys.stderr)
        return 1

    sessions = sorted({s for _r, _sc, sp in items for s in [attr(sp, "session.id")] if s})
    if args.save:
        for session in sessions or ["no-session"]:
            folder = os.path.join(args.save, re.sub(r"[^A-Za-z0-9._-]+", "_", session))
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "scope.jsonl"), "w", encoding="utf-8") as fh:
                for request in to_requests([i for i in items if attr(i[2], "session.id") in (session, None)], args.batch):
                    fh.write(json.dumps(request, ensure_ascii=False) + "\n")
            print(f"saved {folder}/scope.jsonl")

    rewriter = Rewriter(items, app_name=args.app_name)
    replayed = rewriter.items(items)
    replayed.sort(key=lambda i: int(i[2].get("startTimeUnixNano") or 0))
    body = [i for i in replayed if i[2].get("name") != SESSION_END]
    ends = [i for i in replayed if i[2].get("name") == SESSION_END]

    names: Dict[str, int] = {}
    for _r, _s, span in replayed:
        suffix = span["name"].rsplit(".", 1)[-1] if "." in span["name"] else span["name"]
        names[suffix] = names.get(suffix, 0) + 1
    print(f"{len(replayed)} spans ({', '.join(f'{v} {k}' for k, v in sorted(names.items()))}); "
          f"shifted by {rewriter.delta_ns / NS / 3600:.2f} h")
    for old in sessions:
        print(f"session {old} -> {rewriter.sessions[old]}")
    if not ends:
        print("WARN: no session.end span: SCOPE will not analyse this session until one arrives", file=sys.stderr)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            for request in to_requests(body + ends, args.batch):
                fh.write(json.dumps(request, ensure_ascii=False) + "\n")
        print(f"wrote {args.out}")
    if args.dry_run:
        return 0

    try:
        for request in to_requests(body, args.batch):
            post(args.endpoint, request)
        if ends:
            time.sleep(max(args.settle, 0))
            for request in to_requests(ends, args.batch):
                post(args.endpoint, request)
    except (urllib.error.URLError, OSError, RuntimeError) as exc:
        print(f"replay failed sending to {args.endpoint}: {exc}", file=sys.stderr)
        return 2
    print(f"sent to {args.endpoint}; the session shows in SCOPE once its workers finish")
    return 0


if __name__ == "__main__":
    sys.exit(main())
