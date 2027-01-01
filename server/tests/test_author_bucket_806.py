from types import SimpleNamespace

from realminute.recording.manager import session_status_bucket


def _stub(**kw):
    base = dict(metadata_damaged="", review_stage="idle",
                transcribe_status="idle", minutes_current_version=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_author_skipped_buckets_failed_without_version():
    assert session_status_bucket(_stub(review_stage="author_skipped")) == "failed"


def test_author_skipped_buckets_failed_with_version():
    assert session_status_bucket(
        _stub(review_stage="author_skipped", minutes_current_version=2)) == "failed"
