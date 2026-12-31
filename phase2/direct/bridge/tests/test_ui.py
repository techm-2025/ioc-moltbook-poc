"""Offline test of the web page's server (bridge/ui/server.py): it passes the bus's stream on, gives the saved threads and failure
counts, and nothing can be sent through it.

    uv run bridge/tests/test_ui.py
"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import server  # noqa: E402


class FakeBus(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f"id: 8\ndata: {self.path}\n\n".encode())

    def log_message(self, *args):
        pass


class Page(unittest.TestCase):
    def serve(self, handler):
        http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return f"http://127.0.0.1:{http.server_port}"

    def status(self, url, **kw):
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, **kw), timeout=5)
        e.exception.close()
        return e.exception.code

    def test_it_only_reads(self):
        server.BUS_URL, page = self.serve(FakeBus), self.serve(server.Handler)
        read = lambda path: urllib.request.urlopen(page + path, timeout=5).read().decode()
        self.assertEqual(read("/"), server.PAGE.read_text(encoding="utf-8"))
        self.assertEqual(read("/?post=p1"), read("/"))
        self.assertEqual(read("/stream?after=7"), "id: 8\ndata: /stream?after=7\n\n")
        self.assertEqual([self.status(page + p) for p in ("/messages", "/stream?after=x", "/../server.py")], [404] * 3)
        self.assertEqual(self.status(page + "/messages", data=b"{}", method="POST"), 501)
        server.BUS_URL = "http://127.0.0.1:1"
        self.assertEqual(self.status(page + "/stream"), 502)

    def test_the_failures_of_each_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, server, "DIRECT", server.DIRECT)
        server.DIRECT = root = Path(tmp.name)
        self.assertEqual(server.saved(), {"threads": [], "failures": {}})          # a new checkout

        def write(path, data):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(data if isinstance(data, str) else json.dumps(data))
        found = lambda app, total, **more: {"application": app, "total": total, "by_confidence": {"low": 1, "high": 2}, **more}
        write("bridge/simulator/threads/015.json", {"post": {"id": "p1"}, "comments": []})
        write("cognitive_failures/moltbook-original_s1.json", found("moltbook-original", 3, post_id="p1", model="m"))
        write("cognitive_failures/moltbook-skills_s2.json", found("moltbook-skills", 4, post_id="p1"))
        write("cognitive_failures/ioc_s3.json", found("ioc", 5))
        write("cognitive_failures/half.json", '{"total": ')
        write("conversations/015-1/failures.json", found("moltbook-skills", 4))
        write("conversations/015-1/bus.json", [{"text": json.dumps({"run": "r1", "forum": 0})}])
        got = server.saved()
        self.assertEqual(got["threads"], [{"name": "015", "post": {"id": "p1"}, "comments": []}])
        self.assertEqual({k: f["total"] for k, f in got["failures"].items()},
                         {"p1": 3, "moltbook-original_s1": 3, "moltbook-skills_s2": 4, "ioc_s3": 5, "r1": 4})
        self.assertEqual(got["failures"]["p1"], {"total": 3, "high": 2, "model": "m"})


if __name__ == "__main__":
    unittest.main()
