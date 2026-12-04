#!/usr/bin/env python3
"""Offline test for MyceliumClient.clear_room_plan: only 'plan/' memory keys are deleted, and a
failing Mycelium never raises.

    docker compose run --rm -T --no-deps --entrypoint python bridge tests/test_clear_plan.py
    python3 bridge/tests/test_clear_plan.py      # from phase1/mycelium/, if `requests` is installed
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bridge_service  # noqa: E402


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def run(memory, fail_list=False):
    deleted = []
    def fake_get(url, params=None, timeout=0):
        return Resp(500) if fail_list else Resp(200, memory)
    def fake_delete(url, timeout=0):
        deleted.append(url.split("/memory/", 1)[1])
        return Resp(204)
    bridge_service.requests.get, bridge_service.requests.delete = fake_get, fake_delete
    out = bridge_service.MyceliumClient("http://x").clear_room_plan("room")
    return out, deleted


def main():
    results = []
    out, deleted = run([{"key": "plan/title"}, {"key": "plan/tasks"}, {"key": "notes/keep"}])
    results.append(("deletes only plan/ keys", out == deleted == ["plan/title", "plan/tasks"]))
    out, deleted = run([])
    results.append(("empty room is a no-op", out == [] and deleted == []))
    out, deleted = run({"memories": [{"key": "plan/tasks"}]})
    results.append(("accepts a {'memories': [...]} response", out == ["plan/tasks"]))
    out, deleted = run([], fail_list=True)
    results.append(("a failing Mycelium does not raise", out == [] and deleted == []))
    for name, ok in results:
        print(("PASS" if ok else "FAIL"), name)
    passed = sum(ok for _, ok in results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
