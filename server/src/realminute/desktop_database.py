from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import json
import logging
import secrets
from pathlib import Path
import socket
import ssl
import threading
import time
from typing import Callable

from realminute.fields import is_whole_number
from realminute.fileio import atomic_write_text
from realminute.mcp_context import MAX_HITS, MAX_QUERY_CHARS, MAX_SNIPPET_CHARS, format_reference

log = logging.getLogger(__name__)

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 5000
SEARCH_DEADLINE_SECONDS = 12
POLL_SECONDS = 0.1
MAX_CONCURRENT_SEARCHES = 2
MAX_STORED_BYTES = 2560
MAX_HOST_CHARS = 255
MAX_NAME_CHARS = 63
MAX_PASSWORD_CHARS = 200
DB_REFERENCE_HEADING = "### [데이터베이스 검색 참고 자료]"
UNCONFIRMED_NOTE = "사내 자료 발췌는 보내기를 확인하지 않아 참고 없이 작성했습니다."

READ_ONLY_MESSAGES = {
    "powerful_role": "관리 권한이 있는 계정은 연결할 수 없습니다. 읽기 전용 계정을 쓰세요.",
    "member": "다른 역할의 구성원인 계정은 연결할 수 없습니다. 별도 읽기 전용 계정을 쓰세요.",
    "can_write": "쓰기 권한이 있는 계정은 연결할 수 없습니다. SELECT만 허용한 계정을 쓰세요.",
    "can_create": "생성 권한이 있는 계정은 연결할 수 없습니다. 읽기 전용 계정을 쓰세요.",
    "owner": "객체 소유자 계정은 연결할 수 없습니다. 별도 읽기 전용 계정을 쓰세요.",
    "schema_missing": "realminute_connect.projects 또는 documents 표를 읽을 수 없습니다. 스키마와 SELECT 권한을 확인하세요.",
}


class DatabaseRefused(ValueError):
    safe_to_show = True

    def __init__(self, message: str, kind: str = "invalid") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Connection:
    host: str
    port: int
    dbname: str
    user: str
    password: str
    send_to: str = ""
    remember: str = ""


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _serialize(connection: Connection) -> str:
    raw = json.dumps(
        {
            "host": connection.host,
            "port": connection.port,
            "dbname": connection.dbname,
            "user": connection.user,
            "password": connection.password,
            "send_to": connection.send_to,
            "remember": connection.remember,
        },
        ensure_ascii=False,
    )
    if len(raw.encode("utf-8")) > MAX_STORED_BYTES:
        raise DatabaseRefused("연결 정보가 너무 깁니다. 길이를 줄여 다시 입력하세요.", kind="too_long")
    return raw


def parse_connection(payload: object, *, require_send_to: bool = False) -> Connection:
    if not isinstance(payload, dict):
        raise DatabaseRefused("연결 정보 형식을 확인하세요.")
    host_raw = payload.get("host")
    dbname_raw = payload.get("dbname")
    user_raw = payload.get("user")
    password_raw = payload.get("password", "")
    port_raw = payload.get("port", 5432)
    send_to_raw = payload.get("send_to", "")
    remember = payload.get("remember", "")

    if not isinstance(host_raw, str) or not isinstance(dbname_raw, str) or not isinstance(user_raw, str):
        raise DatabaseRefused("주소, 데이터베이스 이름, 계정을 입력하세요.")
    if not isinstance(password_raw, str) or not isinstance(send_to_raw, str):
        raise DatabaseRefused("연결 정보 형식을 확인하세요.")
    if not is_whole_number(port_raw, 1, 65535):
        raise DatabaseRefused("포트는 1에서 65535 사이 숫자로 입력하세요.")
    if any(_has_control(raw) for raw in (host_raw, dbname_raw, user_raw, password_raw, send_to_raw)):
        raise DatabaseRefused("입력값에 허용되지 않는 제어 문자가 있습니다.")

    host = host_raw.strip()
    dbname = dbname_raw.strip()
    user = user_raw.strip()
    send_to = send_to_raw.strip()

    if not host or len(host) > MAX_HOST_CHARS or "," in host or host.startswith("/") or "=" in host:
        raise DatabaseRefused("데이터베이스 주소를 확인하세요.")
    if not dbname or len(dbname) > MAX_NAME_CHARS or "=" in dbname or "://" in dbname:
        raise DatabaseRefused("데이터베이스 이름을 확인하세요.")
    if not user or len(user) > MAX_NAME_CHARS or "=" in user or "://" in user:
        raise DatabaseRefused("데이터베이스 계정을 확인하세요.")
    if len(password_raw) > MAX_PASSWORD_CHARS:
        raise DatabaseRefused("비밀번호 형식을 확인하세요.")
    if require_send_to and not send_to:
        raise DatabaseRefused("작성 AI 정보를 확인하세요.")

    connection = Connection(
        host=host,
        port=port_raw,
        dbname=dbname,
        user=user,
        password=password_raw,
        send_to=send_to,
        remember=remember if isinstance(remember, str) else "",
    )
    _serialize(connection)
    return connection


def _is_loopback(host: str) -> bool:
    return host.lower().strip("[]") in LOOPBACK_HOSTS


def _write_root_bundle(roots_dir: Path) -> Path:
    context = ssl.create_default_context()
    blocks = []
    for der in context.get_ca_certs(binary_form=True):
        encoded = base64.encodebytes(der).decode("ascii")
        blocks.append(f"-----BEGIN CERTIFICATE-----\n{encoded}-----END CERTIFICATE-----\n")
    target = roots_dir / "db-roots.pem"
    atomic_write_text(target, "".join(blocks))
    return target


def _probe_socket(host: str, port: int, timeout: int) -> None:
    with socket.create_connection((host, port), timeout=timeout):
        pass


class Databases:
    def __init__(
        self,
        store,
        *,
        shared_pc: bool = False,
        open_adapter=None,
        roots_dir: Path | None = None,
        probe_socket=None,
    ) -> None:
        self.store = store
        self._custom_open = open_adapter
        self._roots_dir = roots_dir
        self._probe_fn = probe_socket if probe_socket is not None else (_probe_socket if open_adapter is None else None)
        self._search_slots = threading.BoundedSemaphore(MAX_CONCURRENT_SEARCHES)
        self._write_lock = threading.Lock()
        self._revision = 0
        self._saved_as = secrets.token_hex(16)
        if shared_pc:
            self.reason = "공용 PC에서는 데이터베이스 연결을 저장하지 않습니다."
        elif store is None:
            self.reason = "이 운영체제의 데이터베이스 연결 저장은 준비 중입니다. 지금은 Windows 설치 앱에서만 됩니다."
        else:
            self.reason = ""

    @property
    def supported(self) -> bool:
        return not self.reason

    def _load(self) -> Connection | None:
        if not self.supported:
            return None
        try:
            raw = self.store.read()
        except OSError:
            return None
        if not raw:
            return None
        try:
            return parse_connection(json.loads(raw))
        except (ValueError, json.JSONDecodeError, TypeError):
            return None

    def conninfo(self, connection: Connection) -> dict[str, object]:
        params: dict[str, object] = {
            "host": connection.host,
            "port": connection.port,
            "dbname": connection.dbname,
            "user": connection.user,
            "password": connection.password,
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "options": f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
        }
        if not _is_loopback(connection.host):
            params["sslmode"] = "verify-full"
            if self._roots_dir is not None:
                params["sslrootcert"] = str(_write_root_bundle(self._roots_dir))
        return params

    def _open_adapter(self, connection: Connection):
        params = self.conninfo(connection)
        if self._custom_open is not None:
            return self._custom_open(params)
        from realminute_connect.adapters.postgres import PostgresAdapter

        return PostgresAdapter(**params)

    def _verify(self, connection: Connection) -> None:
        if self._probe_fn is not None:
            try:
                self._probe_fn(connection.host, connection.port, CONNECT_TIMEOUT_SECONDS)
            except OSError:
                raise DatabaseRefused("데이터베이스 주소에 닿지 못했습니다. 주소와 포트를 확인하세요.", kind="unreachable") from None
        try:
            adapter = self._open_adapter(connection)
            violation = adapter.check_read_only()
        except DatabaseRefused:
            raise
        except Exception:
            raise DatabaseRefused("로그인 또는 인증서 확인에 실패했습니다. 계정, 비밀번호, TLS 설정을 확인하세요.", kind="auth_or_tls") from None
        if violation:
            raise DatabaseRefused(READ_ONLY_MESSAGES.get(violation, "읽기 전용 계정만 연결할 수 있습니다."), kind=violation)

    def status(self) -> dict[str, object]:
        connection = self._load()
        return {
            "supported": self.supported,
            "reason": self.reason,
            "stored": connection is not None,
            "host": connection.host if connection else "",
            "port": connection.port if connection else 5432,
            "dbname": connection.dbname if connection else "",
            "user": connection.user if connection else "",
            "send_to": connection.send_to if connection else "",
            "remembered": bool(connection and connection.remember and connection.remember == connection.send_to),
        }

    def test(self, connection: Connection | None = None) -> None:
        if not self.supported:
            raise DatabaseRefused(self.reason, kind="unsupported")
        target = connection if connection is not None else self._load()
        if target is None:
            raise DatabaseRefused("저장된 데이터베이스 연결이 없습니다.", kind="missing")
        self._verify(target)

    def save(self, connection: Connection) -> None:
        self._save_unless_changed(connection, self._revision)

    def _save_unless_changed(self, connection: Connection, since: int) -> None:
        if not self.supported:
            raise DatabaseRefused(self.reason, kind="unsupported")
        raw = _serialize(connection)
        self._verify(connection)
        with self._write_lock:
            if self._revision != since:
                raise DatabaseRefused("확인하는 동안 연결이 바뀌었거나 삭제돼 저장하지 않았습니다. 다시 확인하세요.", kind="changed")
            self.store.write(raw)
            self._revision += 1
            self._saved_as = secrets.token_hex(16)

    def allow(self, provider: str) -> None:
        since = self._revision
        connection = self._load()
        if connection is None:
            raise DatabaseRefused("저장된 데이터베이스 연결이 없습니다.", kind="missing")
        self._save_unless_changed(replace(connection, send_to=provider, remember=""), since)

    def stop_asking_for(self, provider: str, shown: object) -> None:
        with self._write_lock:
            connection = self._load()
            if connection is None or connection.send_to != provider or shown != self._saved_as:
                raise DatabaseRefused("데이터베이스 연결이나 작성 AI가 바뀌었습니다. 다시 확인하세요.", kind="changed")
            self.store.write(_serialize(replace(connection, remember=provider)))
            self._revision += 1

    def _load_saved(self) -> tuple[Connection | None, str]:
        with self._write_lock:
            return self._load(), self._saved_as

    def confirmation_token(self, provider: str) -> str:
        connection, saved_as = self._load_saved()
        asks = connection and connection.send_to == provider and connection.remember != provider
        return saved_as if asks else ""

    def reference_if_confirmed(self, query: str, provider: str, should_cancel: Callable[[], bool], *,
                               confirmed: str = "") -> tuple[str, str]:
        connection, saved_as = self._load_saved()
        if connection is None:
            return "", ""
        if connection.send_to == provider and not (confirmed == saved_as or connection.remember == provider):
            return "", UNCONFIRMED_NOTE
        return self.reference(query, provider, should_cancel, only=connection)

    def delete(self) -> None:
        if self.store is not None:
            with self._write_lock:
                self._revision += 1
                self._saved_as = secrets.token_hex(16)
                self.store.delete()

    def _search_once(
        self, connection: Connection, query: str, active: list[object],
    ) -> list[str]:
        adapter = self._open_adapter(connection)
        active.append(adapter)
        if hasattr(adapter, "search_if_read_only"):
            violation, result = adapter.search_if_read_only(query, limit=MAX_HITS)
        else:
            violation = adapter.check_read_only()
            result = adapter.search(query, limit=MAX_HITS) if not violation else {"hits": []}
        if violation:
            raise DatabaseRefused(READ_ONLY_MESSAGES.get(violation, "읽기 전용 계정만 연결할 수 있습니다."), kind=violation)
        hits = result.get("hits") if isinstance(result, dict) else None
        if not isinstance(hits, list):
            return []
        snippets: list[str] = []
        for hit in hits[:MAX_HITS]:
            if isinstance(hit, dict) and isinstance(snippet := hit.get("snippet"), str):
                cleaned = snippet[:MAX_SNIPPET_CHARS].strip()
                if cleaned:
                    snippets.append(cleaned)
        return snippets

    @staticmethod
    def _cancel_active(active: list[object]) -> None:
        if active:
            cancel = getattr(active[0], "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass

    def reference(self, query: str, provider: str, should_cancel: Callable[[], bool], *,
                  only: Connection | None = None) -> tuple[str, str]:
        if not self.supported:
            return "", ""
        connection = self._load()
        if connection is None or (only is not None and connection != only):
            return "", ""
        if connection.send_to != provider:
            return "", "데이터베이스 참고를 쓰려면 첫 설정에서 다시 확인하세요."
        cleaned_query = (query or "").strip()[:MAX_QUERY_CHARS]
        if not cleaned_query or should_cancel():
            return "", ""
        if not self._search_slots.acquire(blocking=False):
            log.warning("desktop database search skipped: too many active searches")
            return "", "데이터베이스를 읽지 못해 참고 없이 작성했습니다."

        outcome: list[tuple[list[str] | None, BaseException | None]] = []
        active: list[object] = []
        done = threading.Event()

        def run() -> None:
            try:
                outcome.append((self._search_once(connection, cleaned_query, active), None))
            except BaseException as exc:
                outcome.append((None, exc))
            finally:
                self._search_slots.release()
                done.set()

        deadline = time.monotonic() + SEARCH_DEADLINE_SECONDS
        threading.Thread(target=run, name="desktop-db-search", daemon=True).start()
        while not done.wait(POLL_SECONDS):
            if should_cancel():
                self._cancel_active(active)
                return "", ""
            if time.monotonic() >= deadline:
                self._cancel_active(active)
                log.warning("desktop database search timed out")
                return "", "데이터베이스를 읽지 못해 참고 없이 작성했습니다."

        if should_cancel() or self._load() != connection:
            return "", ""
        snippets, failure = outcome[0]
        if failure is not None or snippets is None:
            log.warning("desktop database search failed: kind=%s", getattr(failure, "kind", type(failure).__name__))
            return "", "데이터베이스를 읽지 못해 참고 없이 작성했습니다."
        if not snippets:
            return "", ""
        return format_reference(snippets, heading=DB_REFERENCE_HEADING), f"데이터베이스 문서 {len(snippets)}건을 참고했습니다."
