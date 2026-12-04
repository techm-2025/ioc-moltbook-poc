"""Bus storage and fan-out (stdlib only). Run from phase1/ioc_protocol/direct/bus:   python3 tests/test_bus_core.py

The FastAPI wiring in app.py is not covered here (it needs fastapi); it is exercised by `docker compose up`.
"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bus_core import Bus  # noqa: E402


class BusCoreTests(unittest.TestCase):
    def test_sequence_order_and_cursor(self):
        async def go():
            bus = Bus()
            seqs = [await bus.publish("a", f"m{i}") for i in range(3)]
            return seqs, [m["text"] for m in bus.since(1)], bus.since(3)
        seqs, after1, after3 = asyncio.run(go())
        self.assertEqual(seqs, [1, 2, 3])
        self.assertEqual(after1, ["m1", "m2"])
        self.assertEqual(after3, [])

    def test_text_is_stored_verbatim(self):
        text = '<concord-init a="1">\n  <x>&amp; é ✓</x>\n</concord-init>  \n'
        async def go():
            bus = Bus()
            await bus.publish("bridge", text)
            return bus.since(0)[0]["text"]
        self.assertEqual(asyncio.run(go()), text)

    def test_wait_after_wakes_on_publish_and_times_out(self):
        async def go():
            bus = Bus()
            waiter = asyncio.create_task(bus.wait_after(0, timeout=5))
            await asyncio.sleep(0.05)
            await bus.publish("a", "hello")
            woke = await waiter
            idle = await bus.wait_after(1, timeout=0.1)
            return [m["text"] for m in woke], idle
        woke, idle = asyncio.run(go())
        self.assertEqual(woke, ["hello"])
        self.assertEqual(idle, [])

    def test_limit_and_bounded_memory(self):
        async def go():
            bus = Bus(max_messages=3)
            for i in range(5):
                await bus.publish("a", f"m{i}")
            return [m["seq"] for m in bus.since(0)], len(bus.since(0, limit=2))
        seqs, limited = asyncio.run(go())
        self.assertEqual(seqs, [3, 4, 5])      # oldest dropped, numbering continues
        self.assertEqual(limited, 2)

    def test_log_survives_restart_and_numbering_continues(self):
        path = os.path.join(tempfile.mkdtemp(), "bus.jsonl")
        async def first():
            bus = Bus(path)
            await bus.publish("a", "one")
            await bus.publish("b", "two")
        asyncio.run(first())
        async def second():
            bus = Bus(path)
            seq = await bus.publish("c", "three")
            return seq, [m["text"] for m in bus.since(0)]
        seq, texts = asyncio.run(second())
        self.assertEqual(seq, 3)
        self.assertEqual(texts, ["one", "two", "three"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
