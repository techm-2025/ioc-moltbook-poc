"""Who may write on the bus. Needs fastapi (bus/requirements.txt).   python3 bus/tests/test_app.py"""
import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import create_app  # noqa: E402


class PostMessage(unittest.TestCase):
    def post(self, *headers):
        app, sent = create_app(""), []
        body = json.dumps({"from": "bridge", "text": "hello"}).encode()

        async def receive():
            return {"type": "http.request", "body": body}

        async def send(message):
            sent.append(message)
        asyncio.run(app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                         "path": "/messages", "raw_path": b"/messages", "query_string": b"", "headers": list(headers)}, receive, send))
        return sent[0]["status"], app.state.bus.last

    def test_programs_write_and_web_pages_do_not(self):
        self.assertEqual(self.post((b"content-type", b"application/json")), (200, 1))
        self.assertEqual(self.post((b"content-type", b"text/plain"), (b"origin", b"https://evil.example"))[1], 0)
        for origin in (b"https://evil.example", b"null"):
            self.assertEqual(self.post((b"content-type", b"application/json"), (b"origin", origin)), (403, 0))


if __name__ == "__main__":
    unittest.main()
