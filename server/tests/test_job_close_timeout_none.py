import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from realminute.job import JobStore, SingleJobRunner


def _event_gate_factory(started, release):
    def _factory(job_id):
        def _work():
            started.set()
            release.wait(timeout=30)
            return None

        return _work

    return _factory


class _JoinEntryRecorder:
    def __init__(self):
        self.entered_none = threading.Event()
        self._originals = []

    def wrap(self, thread):
        original = thread.join

        def _recording_join(timeout=None):
            if timeout is None:
                self.entered_none.set()
            return original(timeout=timeout)

        thread.join = _recording_join
        self._originals.append((thread, original))

    def restore(self):
        for thread, original in self._originals:
            try:
                if getattr(thread, "join", None) is not original:
                    thread.join = original
            except Exception:
                pass
        self._originals.clear()


def _reap(threads, timeout=20.0):
    for thread in threads:
        thread.join(timeout=timeout)


def _owned(runner, extra=()):
    return list(runner._threads.values()) + list(extra)


class TestCloseTimeoutNone(unittest.TestCase):
    def test_close_none_idle_returns_and_workers_already_dead(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = SingleJobRunner(JobStore(Path(tmp)))
            try:
                runner.close(timeout=None)
                self.assertTrue(runner.closed)
                for thread in _owned(runner):
                    self.assertFalse(thread.is_alive())
            finally:
                _reap(_owned(runner))

    def test_close_none_waits_for_event_held_job_then_releases(self):
        started = threading.Event()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            runner = SingleJobRunner(JobStore(Path(tmp)))
            recorder = _JoinEntryRecorder()
            errors = []
            cleanup_errors = []
            done = []
            owned = []
            closer_started = []
            closer = threading.Thread(
                target=self._run_close, args=(runner, None, done, errors), daemon=True
            )
            try:
                runner.submit("s-none", "minutes", {}, _event_gate_factory(started, release))
                self.assertTrue(started.wait(timeout=20))
                owned = _owned(runner)
                for thread in owned:
                    recorder.wrap(thread)
                closer.start()
                closer_started.append(True)
                self.assertTrue(recorder.entered_none.wait(timeout=20))
                self.assertTrue(runner.session_running("s-none"))
                self.assertTrue(closer.is_alive())
                release.set()
                closer.join(timeout=20)
                self.assertFalse(closer.is_alive())
                self.assertEqual(done, [True])
                self.assertTrue(runner.closed)
                for thread in owned:
                    self.assertFalse(thread.is_alive())
            finally:
                release.set()
                if closer_started:
                    closer.join(timeout=20)
                if not done:
                    try:
                        runner.close(timeout=10.0)
                    except Exception as exc:
                        cleanup_errors.append(exc)
                recorder.restore()
                _reap(_owned(runner))
                if errors:
                    raise errors[0]
                if cleanup_errors and sys.exc_info()[0] is None:
                    raise cleanup_errors[0]

    def test_close_none_waits_for_publish_thread(self):
        started = threading.Event()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            runner = SingleJobRunner(JobStore(Path(tmp)))
            lane_recorder = _JoinEntryRecorder()
            pub_recorder = _JoinEntryRecorder()
            errors = []
            cleanup_errors = []
            done = []
            publish_threads = []
            closer_started = []
            closer = threading.Thread(
                target=self._run_close, args=(runner, None, done, errors), daemon=True
            )
            try:
                runner.submit("s-pub", "ingest", {}, _event_gate_factory(started, release))
                self.assertTrue(started.wait(timeout=20))
                publish_threads = list(runner._publish_threads.values())
                self.assertTrue(publish_threads)
                for thread in _owned(runner):
                    lane_recorder.wrap(thread)
                for thread in publish_threads:
                    pub_recorder.wrap(thread)
                closer.start()
                closer_started.append(True)
                self.assertTrue(pub_recorder.entered_none.wait(timeout=20))
                self.assertTrue(runner.session_running("s-pub"))
                self.assertTrue(closer.is_alive())
                release.set()
                closer.join(timeout=20)
                self.assertFalse(closer.is_alive())
                self.assertEqual(done, [True])
                self.assertTrue(runner.closed)
                for thread in _owned(runner, publish_threads):
                    self.assertFalse(thread.is_alive())
            finally:
                release.set()
                if closer_started:
                    closer.join(timeout=20)
                if not done:
                    try:
                        runner.close(timeout=10.0)
                    except Exception as exc:
                        cleanup_errors.append(exc)
                for thread in list(runner._publish_threads.values()):
                    if not any(thread is known for known in publish_threads):
                        publish_threads.append(thread)
                lane_recorder.restore()
                pub_recorder.restore()
                _reap(_owned(runner, publish_threads))
                if errors:
                    raise errors[0]
                if cleanup_errors and sys.exc_info()[0] is None:
                    raise cleanup_errors[0]

    def test_close_finite_timeout_stays_bounded(self):
        started = threading.Event()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            runner = SingleJobRunner(JobStore(Path(tmp)))
            try:
                runner.submit("s-finite", "minutes", {}, _event_gate_factory(started, release))
                self.assertTrue(started.wait(timeout=20))
                begin = time.monotonic()
                runner.close(timeout=0.05)
                self.assertLess(time.monotonic() - begin, 5.0)
                self.assertTrue(runner.closed)
            finally:
                release.set()
                try:
                    runner.close(timeout=10.0)
                finally:
                    _reap(_owned(runner))
                    self.assertFalse(any(t.is_alive() for t in runner._threads.values()))

    @staticmethod
    def _run_close(runner, timeout, done, errors):
        try:
            runner.close(timeout=timeout)
            done.append(True)
        except Exception as exc:
            errors.append(exc)


if __name__ == "__main__":
    unittest.main()
