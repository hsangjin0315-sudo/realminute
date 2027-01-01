import json
import logging
import threading
import time

import pytest

from realminute import desktop_database
from realminute.desktop_database import Connection, DatabaseRefused, Databases, parse_connection


class MemoryStore:
    def __init__(self, value=None):
        self.value = value

    def read(self):
        return self.value

    def write(self, value):
        self.value = value

    def delete(self):
        self.value = None


class FakeAdapter:
    def __init__(self, *, violation="", hits=None, error=None, delay=0.0):
        self.violation = violation
        self.hits = hits if hits is not None else []
        self.error = error
        self.delay = delay
        self.checked = 0
        self.searched = []

    def check_read_only(self):
        self.checked += 1
        if self.error is not None:
            raise self.error
        return self.violation

    def search(self, query, limit=8, project_id=None):
        if self.delay:
            time.sleep(self.delay)
        self.searched.append((query, limit, project_id))
        if self.error is not None:
            raise self.error
        return {"hits": self.hits}


def valid_payload(**overrides):
    base = {
        "host": "db.example.com",
        "port": 5432,
        "dbname": "rm_connect",
        "user": "rm_connect_reader",
        "password": "secret-password-value",
        "send_to": "gemini",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("field, value", [
    ("host", ""),
    ("host", "db1.example.com,db2.example.com"),
    ("host", "/var/run/postgresql"),
    ("host", "db.example.com=1"),
    ("host", "db.example.com\n"),
    ("host", "a" * 256),
    ("port", 0),
    ("port", 65536),
    ("port", True),
    ("port", "5432"),
    ("dbname", ""),
    ("dbname", "rm=connect"),
    ("dbname", "postgres://db.example.com/x"),
    ("dbname", "a" * 64),
    ("user", ""),
    ("user", "reader=1"),
    ("user", "postgres://user"),
    ("user", "a" * 64),
    ("password", "bad\npass"),
    ("password", "p" * 201),
    ("send_to", "gemini\x00"),
])
def test_parse_connection_rejects_invalid_inputs(field, value):
    with pytest.raises(DatabaseRefused):
        parse_connection(valid_payload(**{field: value}))


def test_parse_connection_rejects_oversized_blob(monkeypatch):
    monkeypatch.setattr(desktop_database, "MAX_STORED_BYTES", 100)
    with pytest.raises(DatabaseRefused) as exc_info:
        parse_connection(valid_payload(host="a" * 80, password="p" * 80))
    assert exc_info.value.kind == "too_long"


def test_remote_host_requires_verify_full_and_loopback_does_not(tmp_path):
    store = MemoryStore()
    dbs = Databases(store, open_adapter=lambda params: FakeAdapter(), roots_dir=tmp_path)
    remote = dbs.conninfo(parse_connection(valid_payload(host="db.example.com")))
    assert remote["sslmode"] == "verify-full"
    assert remote["connect_timeout"] == 5
    assert remote["options"] == "-c statement_timeout=5000"
    assert remote["sslrootcert"].endswith("db-roots.pem")
    assert (tmp_path / "db-roots.pem").is_file()

    for host in ("localhost", "127.0.0.1", "::1"):
        local = dbs.conninfo(parse_connection(valid_payload(host=host)))
        assert "sslmode" not in local


def test_failed_read_only_check_prevents_saving_and_never_exposes_password(caplog):
    store = MemoryStore()
    adapter = FakeAdapter(violation="can_write")
    dbs = Databases(store, open_adapter=lambda params: adapter)
    conn = parse_connection(valid_payload())
    with pytest.raises(DatabaseRefused) as exc_info:
        dbs.save(conn)
    assert exc_info.value.kind == "can_write"
    assert store.value is None

    adapter.violation = ""
    dbs.save(conn)
    assert store.value is not None
    status = dbs.status()
    assert status["stored"] is True
    assert status["host"] == "db.example.com"
    assert "password" not in status
    assert "secret-password-value" not in json.dumps(status)
    assert "secret-password-value" not in caplog.text


def test_socket_failure_and_db_error_hide_raw_details(caplog):
    store = MemoryStore()
    secret_error = RuntimeError("FATAL: password failed for user rm_connect_reader at db.example.com")

    def fail_probe(host, port, timeout):
        raise OSError("refused")

    dbs_unreachable = Databases(store, open_adapter=lambda params: FakeAdapter(), probe_socket=fail_probe)
    with pytest.raises(DatabaseRefused) as exc_info:
        dbs_unreachable.test(parse_connection(valid_payload()))
    assert exc_info.value.kind == "unreachable"

    dbs_error = Databases(store, open_adapter=lambda params: FakeAdapter(error=secret_error))
    with caplog.at_level(logging.WARNING):
        with pytest.raises(DatabaseRefused) as exc_info:
            dbs_error.test(parse_connection(valid_payload()))
    assert exc_info.value.kind == "auth_or_tls"
    assert "FATAL" not in str(exc_info.value)
    assert "rm_connect_reader" not in str(exc_info.value)


def test_reference_checks_provider_caps_hits_and_omits_mcp_heading():
    store = MemoryStore()
    hits = [{"snippet": f"문서 {i} " + ("가" * 600)} for i in range(6)]
    adapter = FakeAdapter(hits=hits)
    seen = []

    def open_adapter(params):
        seen.append(params)
        return adapter

    dbs = Databases(store, open_adapter=open_adapter)
    dbs.save(parse_connection(valid_payload(send_to="gemini")))
    seen.clear()

    text, note = dbs.reference("프로젝트", "other", lambda: False)
    assert (text, note) == ("", "데이터베이스 참고를 쓰려면 첫 설정에서 다시 확인하세요.")
    assert seen == []

    text, note = dbs.reference("   ", "gemini", lambda: False)
    assert (text, note) == ("", "")
    assert seen == []

    text, note = dbs.reference("프로젝트", "gemini", lambda: False)
    assert "### [데이터베이스 검색 참고 자료]" in text
    assert "MCP" not in text
    assert note == "데이터베이스 문서 4건을 참고했습니다."
    assert adapter.searched == [("프로젝트", 4, None)]
    assert adapter.checked >= 2
    assert len(seen) == 1
    assert "가" * 500 not in text


def test_reference_cancel_and_deadline_return_promptly(monkeypatch):
    store = MemoryStore()
    adapter = FakeAdapter(hits=[{"snippet": "결과"}], delay=0.5)
    dbs = Databases(store, open_adapter=lambda params: adapter)
    dbs.save(parse_connection(valid_payload(send_to="gemini")))

    cancel_at = threading.Event()

    def trigger():
        time.sleep(0.05)
        cancel_at.set()

    threading.Thread(target=trigger, daemon=True).start()
    started = time.monotonic()
    assert dbs.reference("프로젝트", "gemini", cancel_at.is_set) == ("", "")
    assert time.monotonic() - started < 0.4

    monkeypatch.setattr(desktop_database, "SEARCH_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(desktop_database, "POLL_SECONDS", 0.02)
    started = time.monotonic()
    text, note = dbs.reference("프로젝트", "gemini", lambda: False)
    assert (text, note) == ("", "데이터베이스를 읽지 못해 참고 없이 작성했습니다.")
    assert time.monotonic() - started < 0.4


def test_corrupt_stored_connection_is_treated_as_disconnected():
    store = MemoryStore("{broken json")
    dbs = Databases(store, open_adapter=lambda params: FakeAdapter())
    assert dbs.status()["stored"] is False
    assert dbs.reference("프로젝트", "gemini", lambda: False) == ("", "")


def test_schema_missing_check_is_fail_closed_for_null_and_missing():
    import importlib
    import sys
    import types

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.Error = RuntimeError
    fake_psycopg.IsolationLevel = types.SimpleNamespace(REPEATABLE_READ=1)
    fake_rows = types.ModuleType("psycopg.rows")
    fake_rows.DictRow = dict
    fake_rows.dict_row = lambda *args, **kwargs: None

    saved_psycopg = sys.modules.get("psycopg")
    saved_rows = sys.modules.get("psycopg.rows")
    sys.modules["psycopg"] = fake_psycopg
    sys.modules["psycopg.rows"] = fake_rows
    try:
        postgres = importlib.reload(importlib.import_module("realminute_connect.adapters.postgres"))
    finally:
        if saved_psycopg is None:
            sys.modules.pop("psycopg", None)
        else:
            sys.modules["psycopg"] = saved_psycopg
        if saved_rows is None:
            sys.modules.pop("psycopg.rows", None)
        else:
            sys.modules["psycopg.rows"] = saved_rows

    schema_sql = dict(postgres._READ_ONLY_CHECKS)["schema_missing"]
    assert "to_regclass('realminute_connect.projects') IS NOT NULL" in schema_sql
    assert "to_regclass('realminute_connect.documents') IS NOT NULL" in schema_sql
    assert schema_sql.count("COALESCE(") == 2

    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class Conn:
        def __init__(self, rows):
            self.rows = iter(rows)

        def execute(self, sql):
            return Result(next(self.rows))

    assert postgres.PostgresAdapter._check_read_only_conn(Conn([{"bad": False}] * 6)) == ""
    assert postgres.PostgresAdapter._check_read_only_conn(Conn([{"bad": False}] * 5 + [{"bad": None}])) == "schema_missing"
    assert postgres.PostgresAdapter._check_read_only_conn(Conn([{"bad": False}] * 5 + [None])) == "schema_missing"
    assert postgres.PostgresAdapter._check_read_only_conn(Conn([{"bad": None}])) == "powerful_role"


def test_reference_uses_combined_read_only_search_and_cancels(monkeypatch):
    store = MemoryStore()
    events = []

    class CombinedAdapter:
        def search_if_read_only(self, query, limit=8, project_id=None):
            events.append(("combined", query, limit))
            return "", {"hits": [{"snippet": "문서 내용"}]}

        def cancel(self):
            events.append(("cancel",))

    dbs = Databases(store, open_adapter=lambda params: CombinedAdapter())
    store.write(json.dumps(valid_payload(send_to="gemini")))
    text, note = dbs.reference("프로젝트", "gemini", lambda: False)
    assert "문서 내용" in text and note == "데이터베이스 문서 1건을 참고했습니다."
    assert events == [("combined", "프로젝트", 4)]

    monkeypatch.setattr(desktop_database, "SEARCH_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(desktop_database, "POLL_SECONDS", 0.02)
    release = threading.Event()
    cancelled = threading.Event()

    class HangingAdapter:
        def search_if_read_only(self, query, limit=8, project_id=None):
            release.wait(2)
            return "", {"hits": []}

        def cancel(self):
            cancelled.set()

    dbs_hang = Databases(store, open_adapter=lambda params: HangingAdapter())
    assert dbs_hang.reference("프로젝트", "gemini", lambda: False) == (
        "", "데이터베이스를 읽지 못해 참고 없이 작성했습니다."
    )
    assert cancelled.is_set()
    release.set()


def test_reference_caps_concurrent_hung_searches(monkeypatch):
    store = MemoryStore(json.dumps(valid_payload(send_to="gemini")))
    monkeypatch.setattr(desktop_database, "SEARCH_DEADLINE_SECONDS", 0.04)
    monkeypatch.setattr(desktop_database, "POLL_SECONDS", 0.01)
    release = threading.Event()
    started = []
    lock = threading.Lock()

    class BlockedAdapter:
        def search_if_read_only(self, query, limit=8, project_id=None):
            with lock:
                started.append(1)
            release.wait(2)
            return "", {"hits": []}

        def cancel(self):
            pass

    dbs = Databases(store, open_adapter=lambda params: BlockedAdapter())
    try:
        for _ in range(desktop_database.MAX_CONCURRENT_SEARCHES):
            assert dbs.reference("프로젝트", "gemini", lambda: False)[0] == ""
        started_at_cap = len(started)
        started_time = time.monotonic()
        assert dbs.reference("프로젝트", "gemini", lambda: False) == (
            "", "데이터베이스를 읽지 못해 참고 없이 작성했습니다."
        )
        assert time.monotonic() - started_time < 0.05
        assert len(started) == started_at_cap
    finally:
        release.set()


@pytest.mark.parametrize("write", [
    lambda dbs: dbs.allow("claude"),
    lambda dbs: dbs.save(parse_connection(valid_payload(send_to="claude"))),
], ids=["allow", "save"])
def test_a_connection_deleted_while_it_is_being_checked_stays_deleted(write):
    store = MemoryStore()
    meanwhile = []

    class Adapter(FakeAdapter):
        def check_read_only(self):
            for act in meanwhile:
                act()
            return ""

    dbs = Databases(store, open_adapter=lambda params: Adapter())
    dbs.save(parse_connection(valid_payload(send_to="gemini")))
    meanwhile.append(dbs.delete)

    with pytest.raises(DatabaseRefused):
        write(dbs)
    assert store.value is None
