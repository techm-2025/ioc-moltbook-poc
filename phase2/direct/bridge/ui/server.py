"""The web page: one Moltbook post in its three versions. Read-only: it has no way to send a message.

    GET /                  the page; /?post=<post id> opens that post
    GET /stream?after=N    the bus's own stream (Server-Sent Events): the runs without and with ACCORD and CONCORD
    GET /saved             the original threads, and how many failures SCOPE found in each version, from the files on disk

Runs as the service `ui` of docker-compose.yml, apart from the bridge, so the page is also there when no run is active.
"""
import json
import os
import re
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BUS_URL = os.getenv("BUS_URL", "http://bus:8080")
PAGE = Path(__file__).with_name("index.html")
DIRECT = Path(__file__).resolve().parents[2]


def read(file):
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None        # missing, or being written right now: the page asks again


def saved():
    """`failures` has one entry per version: the post id for the original, the run id on the bus for a live run, and
    <application>_<session id> for a run with ACCORD and CONCORD."""
    threads = [{"name": f.stem, **t} for f in sorted((DIRECT / "bridge/simulator/threads").glob("*.json")) if (t := read(f))]
    failures = {}

    def add(key, found):
        failures[key] = {"total": found["total"], "high": found["by_confidence"].get("high", 0), "model": found.get("model")}

    for file in sorted((DIRECT / "cognitive_failures").glob("*.json"), key=lambda f: f.stat().st_mtime):
        if found := read(file):
            add(file.stem, found)
            if found["application"] == "moltbook-original" and found.get("post_id"):
                add(found["post_id"], found)
    for file in (DIRECT / "conversations").glob("**/failures.json"):
        found, messages = read(file), read(file.with_name("bus.json"))
        if found and messages:
            add(json.loads(messages[0]["text"])["run"], found)
    return {"threads": threads, "failures": failures}


class Handler(BaseHTTPRequestHandler):
    def head(self, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        stream = re.fullmatch(r"/stream(?:\?after=(\d+))?", self.path)
        if self.path.split("?")[0] == "/":
            self.head("text/html; charset=utf-8")
            self.wfile.write(PAGE.read_bytes())
        elif self.path == "/saved":
            body = json.dumps(saved(), ensure_ascii=False).encode()
            self.head("application/json")
            self.wfile.write(body)
        elif stream:
            try:
                # The bus sends a keepalive every 15 seconds, so a longer silence is a lost connection.
                bus = urllib.request.urlopen(f"{BUS_URL}/stream?after={stream[1] or 0}", timeout=40)
            except OSError:
                return self.send_error(502, "the bus does not answer")
            with bus:
                self.head("text/event-stream")
                try:
                    for line in bus:
                        self.wfile.write(line)
                except OSError:
                    pass                      # the page was closed or the bus stopped; an open page connects again
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
