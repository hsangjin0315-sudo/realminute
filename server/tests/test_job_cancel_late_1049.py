import pytest

from realminute.job import JobStore


@pytest.fixture
def store(tmp_path):
    store = JobStore(tmp_path)
    store.create("job", "session", "minutes", {})
    return store


@pytest.mark.parametrize("cancel_result", [None, {"cancelled": {"aborted": False}}])
@pytest.mark.parametrize("late_fields", [
    {"stage": "failed", "error": "전사 실패", "result": {"failure_kind": "silent"}},
    {"error": "뒤늦은 실패"},
    {"result": {"failure_kind": "silent"}},
])
def test_late_failure_preserves_cancelled_record(store, cancel_result, late_fields):
    cancelled = store.update("job", stage="cancelled", error="사용자 취소", result=cancel_result)
    assert store.update("job", **late_fields) == cancelled
    assert store.load("job") == cancelled


def test_stage_less_bookkeeping_keeps_cancel_reason(store):
    store.update("job", stage="cancelled", error="사용자 취소")
    store.update("job", auto_restarted=True, error="서버 재시작")
    record = store.load("job")
    assert record["auto_restarted"] is True
    assert record["error"] == "사용자 취소"


def test_explicit_cancelled_update_saves_late_session(store):
    marker = {"aborted": False}
    store.update("job", stage="cancelled", error="사용자 취소", result={"cancelled": marker})
    store.update("job", stage="cancelled", result={"opencode_session": "synthetic-session"})
    record = store.load("job")
    assert record["result"] == {"cancelled": marker, "opencode_session": "synthetic-session"}
    assert record["error"] == "사용자 취소"
