"""Concurrent-producer regression for issue #517.

A sequential flood test cannot catch the TOCTOU race where eviction and
insertion are separate steps: the thread delivering recording_status(completed)
frees a slot, a concurrent chunk_progress producer steals it, and the final
status is silently dropped. This test deterministically forces that
interleaving and fails without an atomic evict+insert.
"""
import queue
import unittest

from realminute.recording import EventBroadcaster


def _drain(q):
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            return events


class SseStatusSlotStealTest(unittest.TestCase):
    def test_completed_survives_concurrent_slot_steal(self):
        b = EventBroadcaster()
        q = b.subscribe()
        for i in range(200):
            b.broadcast("chunk_progress", {"session_id": "s1", "seq": i})
        self.assertEqual(q.qsize(), 200)

        orig_put = q.put_nowait
        armed = {"on": True}

        def stealing_put(item):
            event, _payload = item
            if armed["on"] and event == "recording_status" and q.qsize() < q.maxsize:
                # A concurrent progress producer slips in between the eviction
                # of a queued progress event and the re-insert of completed,
                # stealing the freed slot.
                armed["on"] = False
                orig_put(("chunk_progress", {"session_id": "s1", "seq": -1}))
            return orig_put(item)

        q.put_nowait = stealing_put
        try:
            b.broadcast("recording_status", {"status": "completed", "session_id": "s1"})
        finally:
            del q.put_nowait  # restore the class-level put_nowait

        events = _drain(q)
        statuses = [p for (e, p) in events if e == "recording_status"]
        self.assertTrue(
            any(p.get("status") == "completed" for p in statuses),
            "concurrent chunk_progress stole the freed slot and completed was dropped",
        )
        self.assertLessEqual(len(events), 200)


if __name__ == "__main__":
    unittest.main()
