from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from realminute.access import GUEST_GROUP, audience_lock

SCRYPT_N = 32768
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
PASSWORD_MIN_CHARS = 12
PASSWORD_MAX_BYTES = 256

DEFAULT_INVITE_TTL_SEC = 72 * 3600
MAX_INVITE_TTL_SEC = 14 * 24 * 3600
DEFAULT_RESET_TTL_SEC = 3600
MAX_RESET_TTL_SEC = 24 * 3600
DEFAULT_SETUP_TTL_SEC = 3600
DEFAULT_SESSION_TTL_SEC = 14 * 24 * 3600
MAX_ROLLING_SESSION_AGE = timedelta(days=90)

MAIL_ACTOR = "mail"
_LINK_UNUSABLE = "링크를 사용할 수 없습니다. 재설정을 다시 요청하세요."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email_norm TEXT NOT NULL,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL,
    pw_salt TEXT NOT NULL,
    pw_hash TEXT NOT NULL,
    groups_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active', 'suspended', 'deleted')),
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_active_email
    ON users(email_norm) WHERE status != 'deleted';

CREATE TABLE IF NOT EXISTS tokens (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('setup', 'invite', 'reset')),
    token_hash TEXT NOT NULL UNIQUE,
    target_user_id TEXT REFERENCES users(id),
    email_hint TEXT,
    name_hint TEXT,
    groups_json TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tokens_kind_target ON tokens(kind, target_user_id);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL REFERENCES users(id),
    csrf_token TEXT NOT NULL,
    session_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class AccountError(ValueError):
    safe_to_show = True


class ScryptBusyError(AccountError):
    pass


class ConflictError(AccountError):
    pass


class InvalidTokenError(AccountError):
    pass


class InvalidCredentialsError(AccountError):
    pass


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def normalize_email(email: str) -> str:
    return unicodedata.normalize("NFC", (email or "").strip().lower())


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def validate_password(password: str, *forbidden: str) -> None:
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_CHARS or not password.strip():
        raise AccountError(f"비밀번호는 {PASSWORD_MIN_CHARS}자 이상이어야 합니다.")
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise AccountError(f"비밀번호는 {PASSWORD_MAX_BYTES}바이트 이하여야 합니다.")
    pw_norm = unicodedata.normalize("NFC", password.strip().lower())
    for value in forbidden:
        if value:
            candidate = unicodedata.normalize("NFC", value.strip().lower())
            if candidate and pw_norm == candidate:
                raise AccountError("비밀번호는 계정 이메일이나 이름과 같을 수 없습니다.")


def hash_password(
    password: str,
    *,
    salt_hex: str | None = None,
    semaphore: threading.BoundedSemaphore | None = None,
) -> tuple[str, str]:
    acquired = False
    if semaphore is not None:
        acquired = semaphore.acquire(blocking=False)
        if not acquired:
            raise ScryptBusyError("로그인 처리가 몰리고 있습니다. 잠시 뒤 다시 시도하세요.")
    try:
        salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt),
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            maxmem=SCRYPT_MAXMEM,
        ).hex()
        return salt, digest
    finally:
        if acquired and semaphore is not None:
            semaphore.release()


def verify_password(
    password: str,
    salt_hex: str,
    expected_hex: str,
    *,
    semaphore: threading.BoundedSemaphore | None = None,
) -> bool:
    if not isinstance(password, str) or len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        return False
    _, actual_hex = hash_password(password, salt_hex=salt_hex, semaphore=semaphore)
    return hmac.compare_digest(actual_hex.encode("ascii"), expected_hex.encode("ascii"))


def _refuse_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refuse symlink {label}: {path}")


def _chmod_private(path: Path, mode: int) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["display_name"],
        "email": row["email"],
        "groups": json.loads(row["groups_json"]),
        "status": row["status"],
        "session_version": row["session_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _public_token(row: sqlite3.Row) -> dict[str, Any]:
    groups = json.loads(row["groups_json"]) if row["groups_json"] else []
    return {
        "id": row["id"],
        "kind": row["kind"],
        "target_user_id": row["target_user_id"],
        "email_hint": row["email_hint"] or "",
        "name_hint": row["name_hint"] or "",
        "groups": groups,
        "created_by": row["created_by"] or "",
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "used_at": row["used_at"],
        "revoked_at": row["revoked_at"],
    }


def _public_session(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "csrf_token": row["csrf_token"],
        "session_version": row["session_version"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "last_seen_at": row["last_seen_at"],
    }


class RateLimiter:
    def __init__(
        self,
        *,
        window_sec: float = 900.0,
        max_failures: int = 5,
        backoffs: tuple[int, ...] = (5, 30, 300),
        max_entries: int = 10_000,
    ) -> None:
        self.window_sec = window_sec
        self.max_failures = max_failures
        self.backoffs = backoffs
        self.max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[list[float], float]] = OrderedDict()

    @staticmethod
    def _bounded(key: str) -> str:
        if len(key) <= 128:
            return key
        return "h:" + hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()

    def _cleanup_locked(self, now: float) -> None:
        if len(self._entries) < self.max_entries and len(self._entries) < 1024:
            return
        cutoff = now - self.window_sec
        expired = [
            key for key, (times, next_ok) in self._entries.items()
            if next_ok <= now and (not times or times[-1] <= cutoff)
        ]
        for key in expired:
            self._entries.pop(key, None)
        while len(self._entries) >= self.max_entries:
            self._entries.popitem(last=False)

    def retry_after_sec(self, key: str, *, now: float | None = None) -> int:
        key = self._bounded(key)
        ts = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return 0
            _, next_ok = entry
            remaining = next_ok - ts
            return math.ceil(remaining) if remaining > 0 else 0

    def record_failure_retry_after_sec(self, key: str, *, now: float | None = None) -> int:
        key = self._bounded(key)
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_sec
        with self._lock:
            entry = self._entries.get(key)
            times: list[float] = []
            next_ok = 0.0
            if entry:
                prev_times, next_ok = entry
                times = [t for t in prev_times if t > cutoff]
            else:
                self._cleanup_locked(ts)
            times.append(ts)
            if len(times) >= self.max_failures:
                idx = min(len(times) - self.max_failures, len(self.backoffs) - 1)
                delay = self.backoffs[idx]
                next_ok = max(next_ok, ts + delay)
            self._entries[key] = (times, next_ok)
            self._entries.move_to_end(key)
            remaining = next_ok - ts
            return math.ceil(remaining) if remaining > 0 else 0

    def reset(self, key: str) -> None:
        key = self._bounded(key)
        with self._lock:
            self._entries.pop(key, None)


class AccountStore:
    def __init__(
        self,
        auth_dir: Path,
        *,
        scrypt_limit: int = 3,
        admin_group: str = "admin",
        approver_group: str = "approver",
        audit_fn: Callable[..., None] | None = None,
        session_ttl_sec: int = DEFAULT_SESSION_TTL_SEC,
    ) -> None:
        if scrypt_limit < 1:
            raise ValueError("scrypt_limit must be >= 1")
        self.auth_dir = Path(auth_dir)
        _refuse_symlink(self.auth_dir, "auth directory")
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        _chmod_private(self.auth_dir, 0o700)

        self.db_path = self.auth_dir / "accounts.sqlite"
        for candidate in (self.db_path, self.auth_dir / "accounts.sqlite-wal", self.auth_dir / "accounts.sqlite-shm"):
            _refuse_symlink(candidate, "database file")

        self.scrypt_semaphore = threading.BoundedSemaphore(scrypt_limit)
        self.admin_group = admin_group
        self.approver_group = approver_group
        self.audit_fn = audit_fn
        self.session_ttl_sec = session_ttl_sec
        self._db_lock = threading.RLock()

        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._db_lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE kind = 'reset' AND COALESCE(created_by, '') != ? "
                "AND used_at IS NULL AND revoked_at IS NULL", (_iso(_now_utc()), MAIL_ACTOR))
        for db_file in (self.db_path, self.auth_dir / "accounts.sqlite-wal", self.auth_dir / "accounts.sqlite-shm"):
            if db_file.exists():
                _chmod_private(db_file, 0o600)

        self._dummy_salt, self._dummy_hash = hash_password(secrets.token_urlsafe(24))

    def close(self) -> None:
        with self._db_lock:
            self._conn.close()

    def _audit(self, actor: str, action: str, target: str, result: str, **detail: Any) -> None:
        if self.audit_fn is None:
            return
        try:
            self.audit_fn(actor, action, target, result, **detail)
        except Exception:
            pass

    def _clean_groups(self, groups: list[str] | tuple[str, ...] | None) -> list[str]:
        if not groups:
            return ["user"]
        seen: list[str] = []
        for g in groups:
            val = str(g).strip()
            if val and val not in seen:
                seen.append(val)
        return seen or ["user"]

    def _validate_email_arg(self, email: str) -> tuple[str, str]:
        raw = (email or "").strip()
        norm = normalize_email(raw)
        if not norm or "@" not in norm or len(norm) > 254:
            raise AccountError("올바른 이메일 주소를 입력하세요.")
        return raw, norm

    def _tx_begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _tx_commit(self) -> None:
        self._conn.execute("COMMIT")

    def _tx_rollback(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def user_count(self) -> int:
        with self._db_lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            return int(row["n"])

    def kept_user_count(self) -> int:
        with self._db_lock:
            return int(self._conn.execute("SELECT COUNT(*) AS n FROM users WHERE status != 'deleted'").fetchone()["n"])

    def bootstrap_admin(self, email: str, name: str, password: str) -> dict[str, Any]:
        raw_email, email_norm = self._validate_email_arg(email)
        display_name = (name or "").strip() or raw_email
        validate_password(password, raw_email, email_norm, display_name)
        salt, pw_hash = hash_password(password, semaphore=self.scrypt_semaphore)
        now = _iso(_now_utc())
        uid = f"local:{uuid.uuid4()}"
        groups = [self.admin_group] if self.admin_group else ["admin"]
        with self._db_lock:
            self._tx_begin()
            try:
                if int(self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]) > 0:
                    raise ConflictError("이미 계정이 등록되어 있어 첫 관리자를 만들 수 없습니다.")
                self._conn.execute(
                    "INSERT INTO users (id, email_norm, email, display_name, pw_salt, pw_hash, "
                    "groups_json, status, session_version, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)",
                    (uid, email_norm, raw_email, display_name, salt, pw_hash, json.dumps(groups), now, now),
                )
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(uid, "auth/bootstrap_admin", uid, "ok")
        return _public_user(row)

    def issue_setup_token(self, *, ttl_sec: int = DEFAULT_SETUP_TTL_SEC) -> tuple[dict[str, Any], str]:
        if ttl_sec <= 0 or ttl_sec > MAX_RESET_TTL_SEC:
            raise AccountError("초기화 코드 유효기간이 올바르지 않습니다.")
        now_dt = _now_utc()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=ttl_sec))
        raw_token = secrets.token_urlsafe(32)
        tid = uuid.uuid4().hex
        with self._db_lock:
            self._tx_begin()
            try:
                if int(self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]) > 0:
                    raise ConflictError("이미 계정이 등록되어 있습니다.")
                self._conn.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE kind = 'setup' AND used_at IS NULL AND revoked_at IS NULL",
                    (now,),
                )
                self._conn.execute(
                    "INSERT INTO tokens (id, kind, token_hash, created_at, expires_at) VALUES (?, 'setup', ?, ?, ?)",
                    (tid, hash_token(raw_token), now, expires),
                )
                row = self._conn.execute("SELECT * FROM tokens WHERE id = ?", (tid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return _public_token(row), raw_token

    def consume_setup_token(self, raw_token: str, email: str, name: str, password: str) -> dict[str, Any]:
        if not raw_token:
            raise InvalidTokenError("초기화 코드를 사용할 수 없습니다.")
        now_dt = _now_utc()
        now = _iso(now_dt)
        thash = hash_token(raw_token)
        with self._db_lock:
            if int(self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]) > 0:
                raise ConflictError("이미 계정이 등록되어 있습니다.")
            tok_preview = self._conn.execute(
                "SELECT used_at, revoked_at, expires_at FROM tokens WHERE token_hash = ? AND kind = 'setup'",
                (thash,),
            ).fetchone()
        if (tok_preview is None or tok_preview["used_at"] or tok_preview["revoked_at"]
                or _parse_iso(tok_preview["expires_at"]) <= now_dt):
            raise InvalidTokenError("초기화 코드를 사용할 수 없습니다.")
        raw_email, email_norm = self._validate_email_arg(email)
        display_name = (name or "").strip() or raw_email
        validate_password(password, raw_email, email_norm, display_name)
        salt, pw_hash = hash_password(password, semaphore=self.scrypt_semaphore)
        uid = f"local:{uuid.uuid4()}"
        groups = [self.admin_group] if self.admin_group else ["admin"]
        with self._db_lock:
            self._tx_begin()
            try:
                if int(self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]) > 0:
                    raise ConflictError("이미 계정이 등록되어 있습니다.")
                tok = self._conn.execute(
                    "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'setup'", (thash,)
                ).fetchone()
                if tok is None or tok["used_at"] or tok["revoked_at"] or _parse_iso(tok["expires_at"]) <= now_dt:
                    raise InvalidTokenError("초기화 코드를 사용할 수 없습니다.")
                self._conn.execute(
                    "INSERT INTO users (id, email_norm, email, display_name, pw_salt, pw_hash, "
                    "groups_json, status, session_version, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)",
                    (uid, email_norm, raw_email, display_name, salt, pw_hash, json.dumps(groups), now, now),
                )
                self._conn.execute("UPDATE tokens SET used_at = ? WHERE id = ?", (now, tok["id"]))
                self._conn.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE kind = 'setup' AND used_at IS NULL AND revoked_at IS NULL",
                    (now,),
                )
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(uid, "auth/setup", uid, "ok")
        return _public_user(row)

    def create_invite(
        self,
        actor: str,
        *,
        email_hint: str = "",
        name_hint: str = "",
        groups: list[str] | tuple[str, ...] | None = None,
        ttl_sec: int = DEFAULT_INVITE_TTL_SEC,
    ) -> tuple[dict[str, Any], str]:
        if ttl_sec <= 0 or ttl_sec > MAX_INVITE_TTL_SEC:
            raise AccountError("초대 유효기간은 최대 14일까지 설정할 수 있습니다.")
        norm_hint = normalize_email(email_hint) if email_hint and email_hint.strip() else ""
        if norm_hint and "@" not in norm_hint:
            raise AccountError("올바른 이메일 주소를 입력하세요.")
        cleaned_groups = self._clean_groups(groups)
        if GUEST_GROUP in cleaned_groups and len(cleaned_groups) > 1:
            raise AccountError("게스트는 다른 권한과 함께 줄 수 없습니다.")
        now_dt = _now_utc()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=ttl_sec))
        raw_token = secrets.token_urlsafe(32)
        tid = uuid.uuid4().hex
        with self._db_lock:
            self._tx_begin()
            try:
                self._conn.execute(
                    "INSERT INTO tokens (id, kind, token_hash, email_hint, name_hint, groups_json, "
                    "created_by, created_at, expires_at) VALUES (?, 'invite', ?, ?, ?, ?, ?, ?, ?)",
                    (tid, hash_token(raw_token), norm_hint or None, (name_hint or "").strip() or None,
                     json.dumps(cleaned_groups), actor, now, expires),
                )
                row = self._conn.execute("SELECT * FROM tokens WHERE id = ?", (tid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(actor, "auth/invite/create", tid, "ok", groups=cleaned_groups)
        return _public_token(row), raw_token

    def list_invites(self) -> list[dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM tokens WHERE kind = 'invite' ORDER BY created_at DESC"
            ).fetchall()
            return [_public_token(row) for row in rows]

    def revoke_invite(self, actor: str, invite_id: str) -> bool:
        now = _iso(_now_utc())
        with self._db_lock:
            self._tx_begin()
            try:
                cur = self._conn.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE id = ? AND kind = 'invite' "
                    "AND used_at IS NULL AND revoked_at IS NULL",
                    (now, invite_id),
                )
                changed = cur.rowcount > 0
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        if changed:
            self._audit(actor, "auth/invite/revoke", invite_id, "ok")
        return changed

    def signup_with_invite(self, raw_token: str, email: str, name: str, password: str) -> dict[str, Any]:
        if not raw_token:
            raise InvalidTokenError("초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요.")
        now_dt = _now_utc()
        now = _iso(now_dt)
        thash = hash_token(raw_token)
        with self._db_lock:
            tok_preview = self._conn.execute(
                "SELECT used_at, revoked_at, expires_at, email_hint FROM tokens WHERE token_hash = ? AND kind = 'invite'",
                (thash,),
            ).fetchone()
        if (tok_preview is None or tok_preview["used_at"] or tok_preview["revoked_at"]
                or _parse_iso(tok_preview["expires_at"]) <= now_dt):
            raise InvalidTokenError("초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요.")
        raw_email, email_norm = self._validate_email_arg(email)
        if tok_preview["email_hint"] and normalize_email(tok_preview["email_hint"]) != email_norm:
            raise InvalidTokenError("초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요.")
        display_name = (name or "").strip() or raw_email
        validate_password(password, raw_email, email_norm, display_name)
        salt, pw_hash = hash_password(password, semaphore=self.scrypt_semaphore)
        uid = f"local:{uuid.uuid4()}"
        with self._db_lock:
            self._tx_begin()
            try:
                tok = self._conn.execute(
                    "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'invite'", (thash,)
                ).fetchone()
                if tok is None or tok["used_at"] or tok["revoked_at"] or _parse_iso(tok["expires_at"]) <= now_dt:
                    raise InvalidTokenError("초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요.")
                if tok["email_hint"] and normalize_email(tok["email_hint"]) != email_norm:
                    raise InvalidTokenError("초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요.")
                existing = self._conn.execute(
                    "SELECT id FROM users WHERE email_norm = ? AND status != 'deleted'", (email_norm,)
                ).fetchone()
                if existing is not None:
                    raise ConflictError("이미 가입되었거나 사용할 수 없는 이메일입니다.")
                groups = self._clean_groups(json.loads(tok["groups_json"]) if tok["groups_json"] else None)
                self._conn.execute(
                    "INSERT INTO users (id, email_norm, email, display_name, pw_salt, pw_hash, "
                    "groups_json, status, session_version, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)",
                    (uid, email_norm, raw_email, display_name, salt, pw_hash, json.dumps(groups), now, now),
                )
                self._conn.execute("UPDATE tokens SET used_at = ? WHERE id = ?", (now, tok["id"]))
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(uid, "auth/signup", uid, "ok", invite_id=tok["id"])
        return _public_user(row)

    def authenticate(self, email: str, password: str) -> dict[str, Any] | None:
        email_norm = normalize_email(email)
        if not isinstance(password, str) or len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
            return None
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE email_norm = ? AND status != 'deleted'", (email_norm,)
            ).fetchone()
        if row is None:
            verify_password(password, self._dummy_salt, self._dummy_hash, semaphore=self.scrypt_semaphore)
            return None
        ok = verify_password(password, row["pw_salt"], row["pw_hash"], semaphore=self.scrypt_semaphore)
        if not ok or row["status"] != "active":
            return None
        return _public_user(row)

    def email_of(self, user_id: str) -> str:
        with self._db_lock:
            row = self._conn.execute("SELECT email_norm FROM users WHERE id = ?", (user_id,)).fetchone()
        return row["email_norm"] if row is not None else ""

    def password_bound_mac(self, email: str, nonce: str) -> str:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT pw_hash FROM users WHERE email_norm = ? AND status = 'active'", (normalize_email(email),)
            ).fetchone()
        if row is None:
            return ""
        return hmac.new(row["pw_hash"].encode("ascii"), nonce.encode("utf-8"), hashlib.sha256).hexdigest()

    def setting(self, key: str) -> str:
        with self._db_lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else ""

    def set_setting(self, key: str, value: str) -> None:
        with self._db_lock:
            if value:
                self._conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            else:
                self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def issue_recovery_code(self, user_id: str) -> str:
        code = secrets.token_urlsafe(24)
        self.set_setting("recovery", json.dumps({"user_id": user_id, "hash": hash_token(code)}))
        self._audit(user_id, "auth/recovery/issue", user_id, "ok")
        return code

    def _recovery_issuer(self, code: str) -> sqlite3.Row | None:
        saved = self.setting("recovery")
        if not saved or not code:
            return None
        entry = json.loads(saved)
        if not hmac.compare_digest(hash_token(code), entry["hash"]):
            return None
        with self._db_lock:
            return self._conn.execute(
                "SELECT * FROM users WHERE id = ? AND status = 'active'", (entry["user_id"],)).fetchone()

    def _refuse_reset_among_many(self) -> None:
        if self.kept_user_count() != 1:
            raise ConflictError("계정이 둘 이상이라 복구 코드로 비밀번호를 바꿀 수 없습니다. 로그인 화면에서 "
                                "다른 사람을 관리자로 올리거나 이 PC의 재설정 명령을 실행하세요.")

    def _revoke_resets(self, user_id: str, now: str) -> None:
        self._conn.execute(
            "UPDATE tokens SET revoked_at = ? WHERE kind = 'reset' AND target_user_id = ? "
            "AND used_at IS NULL AND revoked_at IS NULL", (now, user_id))

    def reset_password_with_unexpiring_code(self, code: str, new_password: str) -> str:
        row = self._recovery_issuer(code)
        if row is None:
            return ""
        self._refuse_reset_among_many()
        uid = row["id"]
        validate_password(new_password, row["email"], row["email_norm"], row["display_name"])
        salt, pw_hash = hash_password(new_password, semaphore=self.scrypt_semaphore)
        with self._db_lock:
            self._tx_begin()
            try:
                issuer = self._recovery_issuer(code)
                if issuer is None or issuer["id"] != uid:
                    self._tx_rollback()
                    return ""
                self._refuse_reset_among_many()
                now = _iso(_now_utc())
                self._conn.execute(
                    "UPDATE users SET pw_salt = ?, pw_hash = ?, session_version = session_version + 1, "
                    "updated_at = ? WHERE id = ?", (salt, pw_hash, now, uid))
                self._revoke_resets(uid, now)
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                self._conn.execute("DELETE FROM settings WHERE key = 'recovery'")
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(uid, "auth/recovery/use", uid, "ok")
        return uid

    def promote_with_recovery_code(self, code: str, email: str) -> str:
        with self._db_lock:
            self._tx_begin()
            try:
                issuer = self._recovery_issuer(code)
                if issuer is not None and self.kept_user_count() < 2:
                    raise ConflictError("계정이 하나뿐이라 올릴 사람이 없습니다. 로그인 화면에서 "
                                        "이 코드로 비밀번호를 다시 정하세요.")
                target = self._conn.execute(
                    "SELECT * FROM users WHERE email_norm = ? AND status = 'active'", (normalize_email(email),)
                ).fetchone()
                groups = json.loads(target["groups_json"]) if target is not None else []
                if (issuer is None or target is None or target["id"] == issuer["id"]
                        or not {GUEST_GROUP, self.admin_group}.isdisjoint(groups)):
                    raise InvalidTokenError("관리자로 올리지 못했습니다. 복구 코드와 이메일을 확인하세요. "
                                            "사용 중인 일반 계정만 올릴 수 있습니다.")
                self._conn.execute("UPDATE users SET groups_json = ?, updated_at = ? WHERE id = ?",
                                   (json.dumps([*groups, self.admin_group]), _iso(_now_utc()), target["id"]))
                self._conn.execute("DELETE FROM settings WHERE key = 'recovery'")
                if self.audit_fn is not None:
                    self.audit_fn("recovery-code", "auth/recovery/promote", target["id"], "ok", issuer=issuer["id"])
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return target["id"]

    def renew_session(self, raw_token: str) -> tuple[dict, dict] | None:
        if not raw_token:
            return None
        with self._db_lock:
            self._tx_begin()
            try:
                pair = self.resolve_session(raw_token)
                if pair is None:
                    self._tx_rollback()
                    return None
                user, session = pair
                now = _now_utc().replace(microsecond=0)
                deadline = _parse_iso(session["created_at"]) + MAX_ROLLING_SESSION_AGE
                expires = min(now + timedelta(seconds=self.session_ttl_sec), deadline)
                if expires <= now or _parse_iso(session["expires_at"]) <= now:
                    self._tx_rollback()
                    return None
                session.update(expires_at=_iso(expires), last_seen_at=_iso(now))
                self._conn.execute(
                    "UPDATE sessions SET expires_at = ?, last_seen_at = ? WHERE id = ?",
                    (session["expires_at"], session["last_seen_at"], session["id"]),
                )
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return user, session

    def extend_session(self, raw_token: str, ttl_sec: int) -> None:
        with self._db_lock:
            self._conn.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                               (_iso(_now_utc() + timedelta(seconds=ttl_sec)), hash_token(raw_token)))

    def create_session(self, user: dict[str, Any], *, ttl_sec: int | None = None) -> tuple[dict[str, Any], str]:
        now_dt = _now_utc()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=ttl_sec or self.session_ttl_sec))
        sid = uuid.uuid4().hex
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        with self._db_lock:
            self._tx_begin()
            try:
                urow = self._conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
                if urow is None or urow["status"] != "active":
                    raise InvalidCredentialsError("활성 계정이 아닙니다.")
                self._conn.execute(
                    "INSERT INTO sessions (id, token_hash, user_id, csrf_token, session_version, "
                    "created_at, expires_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, hash_token(raw_token), urow["id"], csrf_token, urow["session_version"],
                     now, expires, now),
                )
                srow = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return _public_session(srow), raw_token

    def resolve_session(self, raw_token: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if not raw_token:
            return None
        now_dt = _now_utc()
        thash = hash_token(raw_token)
        with self._db_lock:
            row = self._conn.execute(
                "SELECT s.id AS s_id, s.user_id AS s_user_id, s.csrf_token AS s_csrf_token, "
                "s.session_version AS s_version, s.created_at AS s_created_at, "
                "s.expires_at AS s_expires_at, s.last_seen_at AS s_last_seen_at, "
                "u.id, u.email, u.display_name, u.groups_json, u.status, u.session_version, "
                "u.created_at, u.updated_at "
                "FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ?",
                (thash,),
            ).fetchone()
            if row is None:
                return None
            if row["status"] != "active" or row["s_version"] != row["session_version"]:
                return None
            if _parse_iso(row["s_expires_at"]) <= now_dt:
                return None
        user = {
            "id": row["id"],
            "name": row["display_name"],
            "email": row["email"],
            "groups": json.loads(row["groups_json"]),
            "status": row["status"],
            "session_version": row["session_version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        session = {
            "id": row["s_id"],
            "user_id": row["s_user_id"],
            "csrf_token": row["s_csrf_token"],
            "session_version": row["s_version"],
            "created_at": row["s_created_at"],
            "expires_at": row["s_expires_at"],
            "last_seen_at": row["s_last_seen_at"],
        }
        return user, session

    def device_account(self, uid: str, version: int, session_id: str | None = None) -> dict | None:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id, display_name, groups_json FROM users "
                "WHERE id=? AND status='active' AND session_version=?", (uid, version),
            ).fetchone()
            if row is None:
                return None
            if session_id is not None:
                session = self._conn.execute(
                    "SELECT expires_at FROM sessions WHERE id=? AND user_id=? AND session_version=?",
                    (session_id, uid, version),
                ).fetchone()
                if session is None or _parse_iso(session["expires_at"]) <= _now_utc():
                    return None
        return {"id": uid, "name": row["display_name"], "groups": json.loads(row["groups_json"])}

    def revoke_session(self, raw_token: str) -> tuple[str, str] | None:
        if not raw_token:
            return None
        thash = hash_token(raw_token)
        with self._db_lock:
            self._tx_begin()
            try:
                row = self._conn.execute(
                    "SELECT id, user_id FROM sessions WHERE token_hash = ?", (thash,)
                ).fetchone()
                if row is not None:
                    self._conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return (row["user_id"], row["id"]) if row is not None else None

    def revoke_all_sessions(self, user_id: str) -> int:
        now = _iso(_now_utc())
        with self._db_lock:
            self._tx_begin()
            try:
                self._conn.execute(
                    "UPDATE users SET session_version = session_version + 1, updated_at = ? WHERE id = ?",
                    (now, user_id),
                )
                cur = self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                count = cur.rowcount
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        return count

    def request_reset(self, email: str) -> tuple[str, str, str] | None:
        with self._db_lock:
            user = self._conn.execute(
                "SELECT id, email FROM users WHERE email_norm = ? AND status = 'active'", (normalize_email(email),)
            ).fetchone()
            if user is None:
                return None
            open_links = self._conn.execute(
                "SELECT expires_at FROM tokens WHERE kind = 'reset' AND target_user_id = ? "
                "AND used_at IS NULL AND revoked_at IS NULL", (user["id"],)).fetchall()
            if any(_parse_iso(row["expires_at"]) > _now_utc() for row in open_links):
                return None
            return user["id"], user["email"], self.create_reset_token(MAIL_ACTOR, user["id"])[1]

    def revoke_reset(self, raw_token: str) -> None:
        with self._db_lock:
            self._conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE kind = 'reset' AND token_hash = ? "
                "AND used_at IS NULL AND revoked_at IS NULL", (_iso(_now_utc()), hash_token(raw_token)))

    def create_reset_token(self, actor: str, user_id: str) -> tuple[dict[str, Any], str]:
        now_dt = _now_utc()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(seconds=DEFAULT_RESET_TTL_SEC))
        raw_token = secrets.token_urlsafe(32)
        tid = uuid.uuid4().hex
        with self._db_lock:
            self._tx_begin()
            try:
                urow = self._conn.execute(
                    "SELECT id, status FROM users WHERE id = ?", (user_id,)
                ).fetchone()
                if urow is None or urow["status"] != "active":
                    raise AccountError("대상 계정을 찾을 수 없습니다.")
                self._revoke_resets(user_id, now)
                self._conn.execute(
                    "INSERT INTO tokens (id, kind, token_hash, target_user_id, created_by, created_at, expires_at) "
                    "VALUES (?, 'reset', ?, ?, ?, ?, ?)",
                    (tid, hash_token(raw_token), user_id, actor, now, expires),
                )
                row = self._conn.execute("SELECT * FROM tokens WHERE id = ?", (tid,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(actor, "auth/reset/create", user_id, "ok", token_id=tid)
        return _public_token(row), raw_token

    def reset_password_with_token(self, raw_token: str, new_password: str) -> str:
        if not raw_token:
            raise InvalidTokenError(_LINK_UNUSABLE)
        thash = hash_token(raw_token)
        now_dt = _now_utc()
        now = _iso(now_dt)
        with self._db_lock:
            tok_preview = self._conn.execute(
                "SELECT t.used_at, t.revoked_at, t.expires_at, t.target_user_id, "
                "u.email, u.email_norm, u.display_name, u.status "
                "FROM tokens t JOIN users u ON u.id = t.target_user_id "
                "WHERE t.token_hash = ? AND t.kind = 'reset'",
                (thash,),
            ).fetchone()
        if (tok_preview is None or tok_preview["used_at"] or tok_preview["revoked_at"]
                or tok_preview["status"] != "active" or _parse_iso(tok_preview["expires_at"]) <= now_dt):
            raise InvalidTokenError(_LINK_UNUSABLE)
        validate_password(new_password, tok_preview["email"], tok_preview["email_norm"], tok_preview["display_name"])
        salt, pw_hash = hash_password(new_password, semaphore=self.scrypt_semaphore)
        with self._db_lock:
            self._tx_begin()
            try:
                tok = self._conn.execute(
                    "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'reset'", (thash,)
                ).fetchone()
                if tok is None or tok["used_at"] or tok["revoked_at"] or _parse_iso(tok["expires_at"]) <= now_dt:
                    raise InvalidTokenError(_LINK_UNUSABLE)
                uid = tok["target_user_id"]
                urow = self._conn.execute("SELECT status FROM users WHERE id = ?", (uid,)).fetchone()
                if urow is None or urow["status"] != "active":
                    raise InvalidTokenError(_LINK_UNUSABLE)
                self._conn.execute(
                    "UPDATE users SET pw_salt = ?, pw_hash = ?, session_version = session_version + 1, "
                    "updated_at = ? WHERE id = ?",
                    (salt, pw_hash, now, uid),
                )
                self._conn.execute("UPDATE tokens SET used_at = ? WHERE id = ?", (now, tok["id"]))
                self._revoke_resets(uid, now)
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(uid, "auth/reset/complete", uid, "ok")
        return uid

    def reset_password_cli(self, email_or_id: str, new_password: str) -> str:
        target = (email_or_id or "").strip()
        norm = normalize_email(target)
        with self._db_lock:
            urow = self._conn.execute(
                "SELECT * FROM users WHERE (id = ? OR email_norm = ?) AND status != 'deleted'",
                (target, norm),
            ).fetchone()
        if urow is None:
            raise AccountError("대상 계정을 찾을 수 없습니다.")
        validate_password(new_password, urow["email"], urow["email_norm"], urow["display_name"])
        salt, pw_hash = hash_password(new_password, semaphore=self.scrypt_semaphore)
        now = _iso(_now_utc())
        uid = urow["id"]
        with self._db_lock:
            self._tx_begin()
            try:
                self._conn.execute(
                    "UPDATE users SET pw_salt = ?, pw_hash = ?, session_version = session_version + 1, "
                    "updated_at = ? WHERE id = ?",
                    (salt, pw_hash, now, uid),
                )
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                self._revoke_resets(uid, now)
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit("cli", "auth/reset/cli", uid, "ok")
        return uid

    def change_password(self, user_id: str, current_pw: str, new_pw: str) -> None:
        with self._db_lock:
            urow = self._conn.execute(
                "SELECT * FROM users WHERE id = ? AND status = 'active'", (user_id,)
            ).fetchone()
        if urow is None:
            raise InvalidCredentialsError("계정 또는 비밀번호를 확인하세요.")
        if not verify_password(current_pw, urow["pw_salt"], urow["pw_hash"], semaphore=self.scrypt_semaphore):
            raise InvalidCredentialsError("현재 비밀번호가 일치하지 않습니다.")
        validate_password(new_pw, urow["email"], urow["email_norm"], urow["display_name"])
        salt, pw_hash = hash_password(new_pw, semaphore=self.scrypt_semaphore)
        now = _iso(_now_utc())
        with self._db_lock:
            self._tx_begin()
            try:
                self._conn.execute(
                    "UPDATE users SET pw_salt = ?, pw_hash = ?, session_version = session_version + 1, "
                    "updated_at = ? WHERE id = ?",
                    (salt, pw_hash, now, user_id),
                )
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self._revoke_resets(user_id, now)
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(user_id, "auth/password/change", user_id, "ok")

    def _active_group_count(self, group_name: str, *, exclude_user_id: str = "") -> int:
        rows = self._conn.execute(
            "SELECT id, groups_json FROM users WHERE status = 'active'"
        ).fetchall()
        count = 0
        for row in rows:
            if row["id"] == exclude_user_id:
                continue
            if group_name in json.loads(row["groups_json"]):
                count += 1
        return count

    def _ensure_not_last_privileged(self, user_row: sqlite3.Row) -> None:
        if user_row["status"] != "active":
            return
        groups = set(json.loads(user_row["groups_json"]))
        if self.admin_group and self.admin_group in groups:
            if self._active_group_count(self.admin_group, exclude_user_id=user_row["id"]) == 0:
                raise ConflictError("마지막 활성 관리자는 정지하거나 삭제할 수 없습니다.")
        if self.approver_group and self.approver_group in groups:
            if self._active_group_count(self.approver_group, exclude_user_id=user_row["id"]) == 0:
                raise ConflictError("마지막 활성 승인자는 정지하거나 삭제할 수 없습니다.")

    def suspend_user(self, actor: str, user_id: str) -> dict[str, Any]:
        now = _iso(_now_utc())
        with audience_lock, self._db_lock:
            self._tx_begin()
            try:
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                if row is None or row["status"] == "deleted":
                    raise AccountError("대상 계정을 찾을 수 없습니다.")
                self._ensure_not_last_privileged(row)
                self._conn.execute(
                    "UPDATE users SET status = 'suspended', session_version = session_version + 1, "
                    "updated_at = ? WHERE id = ?",
                    (now, user_id),
                )
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self._revoke_resets(user_id, now)
                updated = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(actor, "auth/user/suspend", user_id, "ok")
        return _public_user(updated)

    def reactivate_user(self, actor: str, user_id: str) -> dict[str, Any]:
        now = _iso(_now_utc())
        with audience_lock, self._db_lock:
            self._tx_begin()
            try:
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                if row is None or row["status"] == "deleted":
                    raise AccountError("대상 계정을 찾을 수 없습니다.")
                if row["status"] == "suspended":
                    self._conn.execute(
                        "UPDATE users SET status = 'active', updated_at = ? WHERE id = ?", (now, user_id)
                    )
                updated = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(actor, "auth/user/reactivate", user_id, "ok")
        return _public_user(updated)

    def delete_user(self, actor: str, user_id: str) -> dict[str, Any]:
        now = _iso(_now_utc())
        with audience_lock, self._db_lock:
            self._tx_begin()
            try:
                row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                if row is None:
                    raise AccountError("대상 계정을 찾을 수 없습니다.")
                self._ensure_not_last_privileged(row)
                self._conn.execute(
                    "UPDATE users SET status = 'deleted', pw_salt = '', pw_hash = '', "
                    "session_version = session_version + 1, updated_at = ? WHERE id = ?",
                    (now, user_id),
                )
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self._revoke_resets(user_id, now)
                updated = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                self._tx_commit()
            except BaseException:
                self._tx_rollback()
                raise
        self._audit(actor, "auth/user/delete", user_id, "ok")
        return _public_user(updated)

    def user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._db_lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _public_user(row) if row is not None else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
            return [_public_user(row) for row in rows]
