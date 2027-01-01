"""Regression test for issue #517: final recording_status must reach a stalled SSE viewer."""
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


class SseStatusTailTest(unittest.TestCase):
    def test_completed_status_survives_chunk_flood(self):
        b = EventBroadcaster()
        q = b.subscribe()
        b.broadcast("recording_status", {"status": "recording", "session_id": "s1"})
        for i in range(1200):
            b.broadcast("chunk_progress", {"session_id": "s1", "seq": i})
        b.broadcast("recording_status", {"status": "completed", "session_id": "s1"})
        events = _drain(q)
        statuses = [p for (e, p) in events if e == "recording_status"]
        self.assertTrue(
            any(p.get("status") == "completed" for p in statuses),
            "stalled viewer never received recording_status(completed)",
        )
        self.assertTrue(
            any(p.get("status") == "recording" for p in statuses),
            "earlier recording_status(recording) was evicted by chunk_progress",
        )

    def test_queue_stays_bounded_under_flood(self):
        b = EventBroadcaster()
        q = b.subscribe()
        for i in range(1200):
            b.broadcast("chunk_progress", {"session_id": "s1", "seq": i})
        self.assertLessEqual(q.qsize(), 200)

    def test_normal_delivery_unaffected(self):
        b = EventBroadcaster()
        q = b.subscribe()
        b.broadcast("recording_status", {"status": "recording", "session_id": "s1"})
        b.broadcast("chunk_progress", {"session_id": "s1", "seq": 0})
        b.broadcast("recording_status", {"status": "completed", "session_id": "s1"})
        events = _drain(q)
        self.assertEqual(
            [e for (e, _) in events],
            ["recording_status", "chunk_progress", "recording_status"],
        )


if __name__ == "__main__":
    unittest.main()
