from collections import OrderedDict, deque
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import struct
import sys
import threading
import time
from typing import Optional

from realminute import vault
from realminute.failure_cause import public_error
from realminute.fileio import atomic_write_text
from realminute.phone_access import Approval
from realminute.phone_discovery import Advertisement, discovery_tag

WEB_COOKIE = "rm_phone"
MOBILE_UPLOAD = "mobile-"
MOBILE_UPLOAD_MAX = 90 * 1024 * 1024
MOBILE_CHUNK_BUNDLE_MAX = 1024 * 1024
MOBILE_CHUNK_MAX_COUNT = 30

SESSION_TTL_SECONDS = 43200
PAIR_CODE_TTL_SECONDS = 300
CHALLENGE_TTL_SECONDS = 30
CHALLENGE_MAX_PENDING = 64
CHALLENGE_RATE_LIMIT = 20
CHALLENGE_RATE_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_BUCKETS = 256

HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
DEVICE_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
HEX_ANY_RE = re.compile(r"^[0-9a-f]+$")


class AccountError(Exception):
    safe_to_show = True

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _LocalMember:
    def __init__(self, target: str):
        self.target = target
        self.identifier = target

    def active(self) -> bool:
        return True


class _LocalMembership:
    def __init__(self, target: str = "local-owner"):
        self._member = _LocalMember(target)

    def member(self, _handler) -> _LocalMember:
        return self._member

    def require(self, member) -> None:
        if member is None or member.target != self._member.target:
            raise AccountError(401, "이 PC와 같은 계정으로 로그인하세요.")


def _check_no_symlink(path: Path) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("refusing symlink path")


def _ensure_private_dir(directory: Path) -> None:
    if directory.is_symlink():
        raise ValueError("refusing symlink directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def _parse_p256_public_key(raw_hex: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    if not isinstance(raw_hex, str) or not HEX_ANY_RE.fullmatch(raw_hex) or len(raw_hex) % 2 != 0:
        raise ValueError("invalid device_pub encoding")
    raw = bytes.fromhex(raw_hex)
    if len(raw) == 65 and raw[0] == 0x04:
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    else:
        pub = serialization.load_der_public_key(raw)
        if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
            raise ValueError("device_pub must be P-256")
    spki_der = pub.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return pub, spki_der


def _challenge_digest(domain: str, *fields: str) -> bytes:
    digest = hashlib.sha256()
    for part in (domain,) + fields:
        raw = part.encode("utf-8")
        digest.update(struct.pack(">I", len(raw)))
        digest.update(raw)
    return digest.digest()


def _sign_digest(priv_key, digest: bytes) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    sig = priv_key.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    return sig.hex()


def _verify_digest(pub_key, sig_hex: str, digest: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    if not isinstance(sig_hex, str) or not HEX_ANY_RE.fullmatch(sig_hex) or len(sig_hex) % 2 != 0:
        return False
    try:
        pub_key.verify(bytes.fromhex(sig_hex), digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        return True
    except (InvalidSignature, ValueError):
        return False


def _extract_bearer(headers) -> str:
    auth = headers.get("Authorization", "") if headers is not None else ""
    if not isinstance(auth, str):
        return ""
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token or not token.isascii() or " " in token:
        return ""
    return token


def read_pc_only(path: Path) -> set[str]:
    _check_no_symlink(path)
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except RecursionError as exc:
        raise ValueError("invalid pc-only.json") from exc
    if not isinstance(entries, list) or not all(isinstance(value, str) for value in entries):
        raise ValueError("invalid pc-only.json")
    return set(entries)


class PersonalDevices:
    def __init__(self, data, backend, membership=None, *,
                 clock=None, mono_clock=None, accounts=None):
        self.data = Path(data)
        self.backend = backend
        self.accounts = accounts
        self.sockets = None
        self.start_endpoint = None
        self.membership = membership if membership is not None else _LocalMembership()
        self._clock = clock or (lambda: int(time.time()))
        self._mono = mono_clock or time.monotonic

        self.lock = threading.RLock()
        self.code_member = None
        self.policy = self.data / "pc-only.json"
        self.private = set()
        self.policy_ok = True

        self.vault_id = ""
        self.devices_path = None
        self.pc_id = ""
        self._pc_priv = None
        self._pc_priv_pem = ""
        self.pc_identity_pub = ""
        self.pc_pin = ""
        self.devices_state = vault.new_state()
        self.listener_enabled = False

        self.enabled = False
        self.code = ""
        self.code_until = 0.0
        self.expires = 0
        self.address = ""
        self.bind_ip = ""
        self.leaf_cert_pin = ""
        self.listener = None
        self.issue = ""
        self.timer = None
        self.owner = None
        self.closed = False
        self.reset_requested = threading.Event()

        self._web_sessions = {}
        self._challenges = {}
        self._challenge_order = deque()
        self._rate_hits = OrderedDict()

        self._load_state()

    def _load_state(self) -> None:
        self._retry_load = False
        try:
            _ensure_private_dir(self.data)
            self.private = read_pc_only(self.policy)
            self._validate_recording_scope_if_present()
            state, self._pc_priv = vault.open_or_create(self.data)
            self.vault_id = state["vault_id"]
            self.devices_path = vault.vault_dir(self.vault_id) / vault.STATE
            self.devices_state = state
            self.pc_id = state["pc_id"]
            self._pc_priv_pem = state["private_key_pem"]
            self.pc_identity_pub = state["public_key_spki_der_hex"]
            self.pc_pin = state["pc_pin"]
            if self.accounts:
                self._revoke([d for d in state["devices"].values()
                              if not d["revoked"] and "approval" in d
                              and self._account(Approval(**d["approval"])) is None])
            self.listener_enabled = state["listener_enabled"] and (self.accounts is None or self.has_paired())
            self.policy_ok = True
        except (AccountError, ImportError, OSError, ValueError) as exc:
            self._retry_load = isinstance(exc, OSError)
            self.policy_ok = False

    def _validate_recording_scope_if_present(self) -> None:
        path = self.policy.with_name("recording-scope")
        _check_no_symlink(path)
        try:
            seed = path.read_text(encoding="ascii")
        except FileNotFoundError:
            return
        if not HEX64_RE.fullmatch(seed):
            raise ValueError("invalid recording-scope")

    def _require_crypto(self) -> None:
        try:
            import cryptography  # noqa: F401
        except ImportError:
            raise AccountError(
                503,
                "휴대폰 연결에는 cryptography 패키지가 필요합니다. realminute[phone-link] 선택 의존성을 설치한 뒤 다시 시도하세요.",
            )

    def _ensure_identity(self) -> None:
        self._require_crypto()
        if self._pc_priv is not None:
            return
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        priv = ec.generate_private_key(ec.SECP256R1())
        spki_der = priv.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        pc_id = secrets.token_hex(16)
        pc_pin = hashlib.sha256(spki_der).hexdigest()
        pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        candidate = {
            **self.devices_state,
            "pc_id": pc_id,
            "pc_pin": pc_pin,
            "private_key_pem": pem,
            "public_key_spki_der_hex": spki_der.hex(),
        }
        vault.save(self.vault_id, candidate)
        self.devices_state = candidate
        self.pc_id = pc_id
        self._pc_priv = priv
        self._pc_priv_pem = pem
        self.pc_identity_pub = spki_der.hex()
        self.pc_pin = pc_pin

    def attach_listener(self, listener) -> None:
        port = self.devices_state.get("listener_port")
        if isinstance(port, int) and 0 < port <= 65535:
            listener.preferred_port = port
        listener.on_port = self._remember_port
        listener.advertise = self._advertise
        self.listener = listener

    def _remember_port(self, port: int) -> None:
        with self.lock:
            if not self.policy_ok or self.devices_state.get("listener_port") == port:
                return
            self.devices_state["listener_port"] = port
            try:
                self._save_devices()
            except (OSError, ValueError):
                print("휴대폰 연결 포트를 저장하지 못했습니다. 다음 실행에서 포트가 바뀔 수 있습니다.",
                      file=sys.stderr, flush=True)

    def _advertise(self, net, port: int):
        return Advertisement(discovery_tag(self.pc_id), str(net.ip), port, net.network)

    def _save_devices(self, **changes) -> None:
        try:
            vault.save(self.vault_id, self.devices_state | changes)
        except (OSError, ValueError):
            committed = vault.load(self.data)
            if committed is not None:
                self.devices_state = committed
                self.listener_enabled = committed["listener_enabled"] and (self.accounts is None or self.has_paired())
            raise
        self.devices_state.update(changes)

    def _hash_token(self, token: str) -> str:
        return hmac.digest(bytes.fromhex(self.pc_id), token.encode("utf-8"), "sha256").hex()

    def _active_leaf_pin(self) -> str:
        pin = ""
        if self.leaf_cert_pin:
            pin = self.leaf_cert_pin
        elif self.listener is not None and getattr(self.listener, "pin", ""):
            pin = self.listener.pin
        if isinstance(pin, str) and HEX64_RE.fullmatch(pin):
            return pin
        return ""

    def _current_account_scope(self, member=None) -> str:
        path = self.policy.with_name("recording-scope")
        _check_no_symlink(path)
        try:
            seed = path.read_text(encoding="ascii")
        except FileNotFoundError:
            seed = secrets.token_hex(32)
            _ensure_private_dir(path.parent)
            atomic_write_text(path, seed, refuse_symlink=True, fsync_dir=True)
        if not HEX64_RE.fullmatch(seed):
            raise ValueError("invalid recording-scope")
        target = member.target if member is not None else self.membership.member(None).target
        return hmac.digest(bytes.fromhex(seed), target.encode("utf-8"), "sha256").hex()

    def _rate_limited(self, bucket_key: str) -> bool:
        now = self._mono()
        hits = self._rate_hits.get(bucket_key)
        if hits is None:
            if len(self._rate_hits) >= RATE_LIMIT_MAX_BUCKETS:
                stale_keys = [
                    key for key, queue in self._rate_hits.items()
                    if not queue or now - queue[-1] >= CHALLENGE_RATE_WINDOW_SECONDS
                ]
                for key in stale_keys:
                    self._rate_hits.pop(key, None)
                while len(self._rate_hits) >= RATE_LIMIT_MAX_BUCKETS:
                    self._rate_hits.popitem(last=False)
            hits = deque()
            self._rate_hits[bucket_key] = hits
        else:
            self._rate_hits.move_to_end(bucket_key)
        while hits and now - hits[0] >= CHALLENGE_RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= CHALLENGE_RATE_LIMIT:
            return True
        hits.append(now)
        return False

    def _store_challenge(self, device_id: str, account_scope: str) -> str:
        now = self._mono()
        expired = [n for n, rec in self._challenges.items() if rec["expires"] <= now]
        for n in expired:
            self._challenges.pop(n, None)
        while len(self._challenges) >= CHALLENGE_MAX_PENDING and self._challenge_order:
            oldest = self._challenge_order.popleft()
            self._challenges.pop(oldest, None)
        server_nonce = secrets.token_hex(32)
        self._challenges[server_nonce] = {
            "device_id": device_id,
            "account_scope": account_scope,
            "expires": now + CHALLENGE_TTL_SECONDS,
        }
        self._challenge_order.append(server_nonce)
        return server_nonce

    def _pop_challenge(self, server_nonce: str, device_id: str) -> Optional[dict]:
        if not isinstance(server_nonce, str) or not HEX64_RE.fullmatch(server_nonce):
            return None
        record = self._challenges.pop(server_nonce, None)
        if record is None:
            return None
        if self._mono() >= record["expires"]:
            return None
        if not hmac.compare_digest(record["device_id"], device_id):
            return None
        return record

    def _clear_runtime(self) -> None:
        self.code = self.issue = ""
        self.enabled = False
        self.code_member = None
        self.owner = None
        self._challenges.clear()
        self._challenge_order.clear()
        for device_id in list(self._web_sessions):
            self.end_web_session(device_id)
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def invalidate(self, token):
        if token == self.owner:
            self.reset_requested.set()

    def close(self):
        with self.lock:
            self.closed = True
            self._clear_runtime()
            if self.listener:
                self.listener.close()

    def clear(self):
        self._clear_runtime()
        if self.listener:
            self.listener.close()

    def _account(self, approval, session_id=None):
        try:
            return self.accounts.device_account(approval.target, approval.version, session_id)
        except (sqlite3.Error, ValueError, OSError) as exc:
            raise AccountError(503, "계정 정보를 확인할 수 없습니다.") from exc

    def _registered_member(self, entry, handler=None):
        if self.closed:
            raise AccountError(503, "앱을 다시 시작하세요.")
        if self.accounts is None and "approval" not in entry:
            return self.membership.member(handler)
        if self.accounts and "approval" in entry:
            approval = Approval(**entry["approval"])
            who = self._account(approval)
            if who:
                if handler is not None:
                    handler.approval = approval
                    handler.phone_user = approval.identity(who, self.private)
                return approval
        raise AccountError(401, "PC에서 이 기기를 다시 연결하세요.")

    def cancel_pending(self, uid, session_id=None):
        if self.code_member and self.code_member.target == uid and (session_id is None or self.owner == session_id):
            self.code_until = 0
            self.prune()

    def _revoke(self, entries):
        if not entries:
            return
        removed = {
            d["device_id"]: dict(d, revoked=True, revoked_at=self._clock(),
                                 session_token_hash="", session_expires_at=0)
            for d in entries
        }
        self._save_devices(devices=self.devices_state["devices"] | removed)
        for device_id in removed:
            self.end_web_session(device_id)
        for nonce, rec in list(self._challenges.items()):
            if rec["device_id"] in removed:
                self._challenges.pop(nonce)

    def revoke_account(self, uid):
        with self.lock:
            self.cancel_pending(uid)
            if not self.policy_ok:
                raise OSError("device store unavailable")
            self._revoke([d for d in self.devices_state["devices"].values()
                          if not d["revoked"] and d.get("approval", {}).get("target") == uid])

    def revoke_device(self, device_id: str) -> bool:
        with self.lock:
            if not self.policy_ok:
                return False
            entry = self.devices_state["devices"].get(device_id)
            if entry is None:
                return False
            if not entry["revoked"]:
                self._revoke([entry])
            return True

    def revoke_all_devices(self) -> int:
        with self.lock:
            if not self.policy_ok:
                return 0
            now = self._clock()
            count = 0
            for entry in self.devices_state["devices"].values():
                if not entry.get("revoked"):
                    entry["revoked"] = True
                    entry["revoked_at"] = now
                    count += 1
                entry["session_token_hash"] = ""
                entry["session_expires_at"] = 0
            self._save_devices()
            self._challenges.clear()
            self._challenge_order.clear()
            return count

    def set_listener_enabled(self, enabled: bool) -> None:
        with self.lock:
            if not self.policy_ok:
                raise AccountError(503, "기기 저장소를 읽지 못했습니다.")
            if enabled:
                self._ensure_identity()
            self._save_devices(listener_enabled=bool(enabled))
            self.listener_enabled = bool(enabled)
            if not self.listener_enabled:
                self._clear_runtime()
                if self.listener is not None:
                    self.listener.close()

    def prune(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            now = self._mono()
            if now >= self.code_until:
                self.code = self.issue = ""
                self.code_member = None
            try:
                if self.code_member and self.accounts:
                    if self._account(self.code_member, self.owner) is None:
                        self.code = self.issue = ""
                        self.code_member = None
                elif self.code_member:
                    self.membership.require(self.code_member)
            except AccountError:
                if self.accounts:
                    self.code = self.issue = ""
                    self.code_member = None
                else:
                    self.clear()
                return
            if self.closed or self.reset_requested.is_set() or not self.code:
                return
            self.timer = threading.Timer(1, self.prune)
            self.timer.daemon = True
            self.timer.start()

    def _verify_device_session(self, device_id: str, token: str, member=None):
        if not self.policy_ok:
            return None, (503, "device_store_unavailable", "기기 저장소를 읽지 못했습니다.")
        if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
            return None, (401, "unknown_device", "PC에서 이 기기를 다시 연결하세요.")
        entry = self.devices_state["devices"].get(device_id)
        if entry is None:
            return None, (401, "unknown_device", "PC에서 이 기기를 다시 연결하세요.")
        if entry.get("revoked"):
            return None, (401, "revoked", "PC에서 이 기기 연결을 해제했습니다.")
        try:
            current_scope = self._current_account_scope(member)
        except (OSError, ValueError):
            return None, (503, "device_store_unavailable", "이 PC의 녹음 보관함을 확인할 수 없습니다.")
        if not hmac.compare_digest(entry.get("account_scope", ""), current_scope):
            return None, (401, "account_mismatch", "PC 계정이 변경되어 기존 연결을 중단했습니다.")
        if not token or not entry.get("session_token_hash"):
            return None, (401, "session_expired", "세션이 만료되었습니다. 다시 인증하세요.")
        expected = self._hash_token(token)
        if not hmac.compare_digest(expected, entry["session_token_hash"]):
            return None, (401, "session_expired", "세션이 만료되었습니다. 다시 인증하세요.")
        if self._clock() >= int(entry.get("session_expires_at", 0)):
            return None, (401, "session_expired", "세션이 만료되었습니다. 다시 인증하세요.")
        return entry, None

    def _issue_device_token(self, entry: dict) -> tuple:
        token = secrets.token_urlsafe(32)
        expires_at = self._clock() + SESSION_TTL_SECONDS
        previous = entry.get("session_token_hash", ""), entry.get("session_expires_at", 0)
        entry["session_token_hash"] = self._hash_token(token)
        entry["session_expires_at"] = expires_at
        try:
            self._save_devices()
        except (OSError, ValueError):
            entry["session_token_hash"], entry["session_expires_at"] = previous
            raise
        return token, expires_at

    def issue_pairing_code(self, *, member=None, ttl_seconds: int = PAIR_CODE_TTL_SECONDS) -> dict:
        with self.lock:
            if not self.policy_ok:
                raise AccountError(503, "기기 저장소를 읽지 못했습니다.")
            self._ensure_identity()
            self.reset_requested.clear()
            self.code_member = member if member is not None else self.membership.member(None)
            self.enabled = True
            self.issue = secrets.token_hex(16)
            self.code = secrets.token_urlsafe(24)
            self.code_until = self._mono() + ttl_seconds
            self.expires = self._clock() + ttl_seconds
            result = {"issue": self.issue, "code": self.code, "expires": self.expires, "pc_pin": self.pc_pin}
            if self.listener is not None and getattr(self.listener, "net", None) is not None:
                result["qr"] = (
                    f"RM2|{self.listener.net.ip}|{self.listener.http.server_port}"
                    f"|{self.pc_pin}|{self.code}|{self.expires}"
                )
            return result

    def _can_view(self, session):
        return (session is not None and session.session_id not in self.private
                and not session.backup_of and session.status != "preparing")

    def _upload_rows(self, key):
        manager = self.backend.session_manager
        return [row for unassigned in (False, True)
                for row in manager.list_sessions(include_chunk_index=False, only_unassigned=unassigned)
                if row.get("upload_key") == MOBILE_UPLOAD + key]

    @staticmethod
    def _upload_key(entry, key):
        if "approval" not in entry:
            return key
        return hashlib.sha256(f"{entry['account_scope']}:{entry['device_id']}:{key}".encode()).hexdigest()

    def _owns_input(self, entry, sid):
        if "approval" not in entry:
            return True
        approval = entry["approval"]
        if sid not in approval["inputs"]:
            return False
        session = self.backend.session_manager.get_session_for_write(sid)
        return self._can_view(session) and session.owner == approval["target"]

    def _upload_state(self, handler, key, sid, data=None):
        session = self.backend.session_manager.get_session_for_write(sid)
        mobile_key = MOBILE_UPLOAD + key
        if session is None or session.upload_key != mobile_key or session.audio_damaged:
            return "mismatch"
        if session.recording_source != "upload":
            if not session.device_recording_key or not session.device_receipts()["complete"]:
                return "mismatch"
            if data is not None and session.audio_sha256() != hashlib.sha256(data).hexdigest():
                return "mismatch"
            return "received"
        entry = handler._meet_upload_keys_or_fail(self.backend).get(mobile_key)
        if entry is not None and (not isinstance(entry, dict) or entry.get("session_id") != sid):
            return "mismatch"
        expected = entry.get("audio_sha") if entry else None
        with session._lock:
            if session._retired or session.chunk_index or session.device_recovery:
                return "mismatch"
            size = session.audio_path.stat().st_size
            receipt = session.chunk_mode, session.bytes_written, session.chunks_received
            pending = receipt == ("none", 0, 0)
            if not size:
                return "empty" if pending and not expected else "mismatch"
            if not pending and receipt != ("single", size, 1):
                return "mismatch"
            if data is None and (pending or not expected):
                return "mismatch"
            digest = session.audio_sha256()
            if not digest:
                raise OSError("unreadable upload")
            if expected and expected != digest:
                return "mismatch"
            if data is not None and (size != len(data) or digest != hashlib.sha256(data).hexdigest()):
                return "mismatch"
            if pending or not expected:
                session.chunk_mode, session.bytes_written, session.chunks_received = "single", size, 1
                try:
                    session._save_metadata()
                except OSError:
                    session.chunk_mode, session.bytes_written, session.chunks_received = receipt
                    raise
        if not expected:
            handler._meet_upload_key_record_or_fail(
                self.backend, mobile_key, {"session_id": sid, "audio_sha": digest})
            return self._upload_state(handler, key, sid)
        return "received"

    def rows(self, owner):
        rows = self.backend.session_manager.list_sessions(include_chunk_index=False)
        return [{"id": row["session_id"], "title": row.get("title") or "회의",
                 "date": row.get("meeting_date") or "",
                 "pc_only": row["session_id"] in self.private,
                 "uploaded": str(row.get("upload_key") or "").startswith(MOBILE_UPLOAD)}
                for row in rows if not row.get("backup_of") and row.get("status") != "preparing"
                and (owner or row["session_id"] not in self.private)]

    def has_paired(self):
        with self.lock:
            return any(self._active(d) for d in self.devices_state["devices"].values())

    def _active(self, entry, uid=None):
        if entry["revoked"]:
            return False
        if self.accounts is None:
            return "approval" not in entry
        if "approval" not in entry:
            return False
        grant = Approval(**entry["approval"])
        return (uid is None or grant.target == uid) and self._account(grant) is not None

    def manage(self, handler):
        if handler.command not in ("GET", "POST") or (handler.command == "POST" and not handler._meet_write_allowed()):
            return handler._err(403, "기기 설정 화면에서 다시 요청하세요.")
        body = handler._meet_read_json(4096) if handler.command == "POST" else None
        with self.lock:
            if self._retry_load:
                self._load_state()
            if not self.policy_ok:
                return handler._err(503, "기기 또는 PC 전용 회의 설정을 읽지 못했습니다.")
            self.prune()
            if self.closed:
                return handler._err(409, "앱을 다시 시작하세요.")
            uid = None
            mine = True
            standalone = self.accounts is None
            if not standalone:
                who, session = handler._local_session()
                uid = who["id"]
                if not self.accounts.device_account(uid, who["session_version"], session["id"]):
                    return handler._err(401, "다시 로그인하세요.")
                mine = self.owner == session["id"]
            if handler.command == "GET":
                active_devices = [
                    {"device_id": d["device_id"], "paired_at": d.get("paired_at", 0)}
                    for d in self.devices_state["devices"].values() if self._active(d, uid)
                ]
                return handler._write_json(200, {
                    "ok": True,
                    "enabled": self.enabled,
                    "can_disable": standalone,
                    "listener_enabled": self.listener_enabled,
                    "listener_running": bool(self.listener is not None and getattr(self.listener, "http", None) is not None),
                    "paired": bool(active_devices),
                    "devices": active_devices,
                    "address": self.address,
                    "pending": bool(mine and self.code),
                    "issue": self.issue if mine else "",
                    "expires": self.expires if mine and self.code else 0,
                    "automatic": self.listener is not None,
                    "pc_pin": self.pc_pin,
                    "rows": [] if self.accounts else self.rows(True),
                })
            action = (body or {}).get("action")
            if not standalone and action not in ("qr", "pair", "cancel", "revoke"):
                return handler._err(403, "이 계정의 기기만 관리할 수 있습니다.")
            if action in ("enable", "disable"):
                try:
                    self.set_listener_enabled(action == "enable")
                except AccountError as exc:
                    return handler._err(exc.status, public_error(exc))
                except (OSError, ValueError):
                    return handler._err(503, "수신 설정을 저장하지 못했습니다. 저장 공간을 확인하고 다시 시도하세요.")
                return handler._write_json(200, {"ok": True, "listener_enabled": self.listener_enabled})
            if action in ("qr", "pair"):
                automatic = action == "qr"
                if self.code and not mine:
                    return handler._err(409, "다른 화면에서 연결을 기다리고 있습니다.")
                if not automatic and self.start_endpoint:
                    try:
                        self.start_endpoint()
                    except OSError:
                        return handler._err(503, "휴대폰 연결 주소를 열 수 없습니다.")
                if automatic != bool(self.listener) or (not automatic and not self.address):
                    return handler._err(409, "연결 상태를 다시 확인하세요.")
                try:
                    member = (Approval.capture(self.backend.session_manager, who, self.private, self.accounts.admin_group)
                              if self.accounts else self.membership.member(handler))
                except AccountError as exc:
                    return handler._err(exc.status, public_error(exc))
                if automatic:
                    try:
                        self._ensure_identity()
                        was_running = self.listener.http is not None
                        self.listener.start()
                    except AccountError as exc:
                        return handler._err(exc.status, public_error(exc))
                    except ImportError:
                        return handler._err(503, "휴대폰 연결에는 cryptography 패키지가 필요합니다. realminute[phone-link] 선택 의존성을 설치한 뒤 다시 시도하세요.")
                    except ValueError:
                        return handler._err(409, "휴대폰과 같은 네트워크 하나만 연결하고 VPN을 끈 뒤 다시 시도하세요.")
                    except Exception:
                        return handler._err(503, "보안 연결을 준비하지 못했습니다. 앱 설치 상태와 네트워크를 확인하세요.")
                    try:
                        self.set_listener_enabled(True)
                    except (OSError, ValueError):
                        if not was_running:
                            self.listener.close()
                        return handler._err(503, "수신 설정을 저장하지 못했습니다. 저장 공간을 확인하고 다시 시도하세요.")
                self.owner = session["id"] if self.accounts else getattr(handler, "device_token", None)
                issued = self.issue_pairing_code(member=member)
                result = {"ok": True, "issue": issued["issue"], "expires": issued["expires"], "address": self.address}
                if automatic:
                    result["qr"] = issued["qr"]
                else:
                    result["code"] = issued["code"]
                self.prune()
                if not self.code:
                    return handler._err(401, "다시 로그인하세요.")
                return handler._write_json(200, result)
            if action == "cancel":
                if not mine or not self.issue or body.get("issue") != self.issue:
                    return handler._err(409, "연결 상태를 다시 확인하세요.")
                self.code_until = 0
                self.prune()
                return handler._write_json(200, {"ok": True})
            if action == "revoke":
                device_id = body.get("device_id")
                if not standalone:
                    entry = self.devices_state["devices"].get(device_id) if isinstance(device_id, str) else None
                    if not entry or not self._active(entry, uid):
                        return handler._err(404, "기기를 찾을 수 없습니다.")
                single = isinstance(device_id, str) and bool(device_id)
                try:
                    if single:
                        if not self.revoke_device(device_id):
                            return handler._err(404, "기기를 찾을 수 없습니다.")
                    else:
                        self.revoke_all_devices()
                        self.clear()
                except (OSError, ValueError):
                    return handler._err(503, "기기 해제를 저장하지 못했습니다. 저장 공간을 확인하고 다시 시도하세요.")
                return handler._write_json(200, {"ok": True})
            if action == "visibility":
                sid = body.get("session_id")
                private = body.get("pc_only")
                if isinstance(sid, str) and isinstance(private, bool):
                    if handler._meet_session(self.backend, sid) is None:
                        return
                    updated = self.private | {sid} if private else self.private - {sid}
                    try:
                        _ensure_private_dir(self.policy.parent)
                        atomic_write_text(
                            self.policy,
                            json.dumps(sorted(updated)),
                            refuse_symlink=True,
                            fsync_dir=True,
                        )
                    except (OSError, ValueError):
                        return handler._err(503, "PC 전용 회의 설정을 저장하지 못했습니다.")
                    self.private = updated
                    return handler._write_json(200, {"ok": True})
            return handler._err(400, "기기 설정을 확인하세요.")

    def _reply(self, handler, status: int, payload: dict, headers: Optional[dict] = None):
        handler.mobile_reply = True
        if headers:
            handler._meet_write_bytes(status, "application/json", json.dumps(payload).encode("utf-8"), headers)
        else:
            handler._write_json(status, payload)

    def pair_hello(self, handler):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "기기 인증 화면에서 다시 요청하세요."})
        body = handler._meet_read_json(4096)
        client_nonce = body.get("client_nonce") if isinstance(body, dict) else None
        if not isinstance(client_nonce, str) or not NONCE_RE.fullmatch(client_nonce):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_nonce", "error": "인증 난수 형식이 올바르지 않습니다."})
        if not self.policy_ok:
            return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 읽지 못했습니다."})
        client_ip = handler.client_address[0] if getattr(handler, "client_address", None) else ""
        with self.lock:
            if self._rate_limited(f"hello:ip:{client_ip}"):
                return self._reply(handler, 429, {"ok": False, "reason": "rate_limited", "error": "잠시 후 다시 시도하세요."})
            self.prune()
            if not self.code:
                return self._reply(handler, 403, {"ok": False, "reason": "invalid_code", "error": "PC에서 새 연결 코드를 받은 뒤 입력하세요."})
            try:
                self._ensure_identity()
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "cryptography_unavailable", "error": public_error(exc)})
            except ValueError:
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 신원 키를 확인하지 못했습니다."})
            leaf_pin = self._active_leaf_pin()
            if not leaf_pin:
                return self._reply(handler, 503, {"ok": False, "reason": "missing_leaf_cert_pin", "error": "보안 연결 인증서를 확인할 수 없습니다."})
            digest = _challenge_digest("RM-PAIR-V2", self.pc_id, client_nonce, leaf_pin)
            return self._reply(handler, 200, {
                "ok": True,
                "pc_id": self.pc_id,
                "pc_identity_pub": self.pc_identity_pub,
                "server_sig": _sign_digest(self._pc_priv, digest),
            })

    def pair(self, handler):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "기기 인증 화면에서 다시 요청하세요."})
        body = handler._meet_read_json(4096)
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        if not self.policy_ok:
            return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 읽지 못했습니다."})

        device_pub_raw = body.get("device_pub")
        if device_pub_raw is None:
            return self._reply(handler, 403, {"ok": False, "reason": "legacy_rm1_disabled", "error": "RM2 연결이 필요합니다."})

        code = body.get("code")
        client_nonce = body.get("client_nonce")
        client_ip = handler.client_address[0] if getattr(handler, "client_address", None) else ""
        with self.lock:
            try:
                self._ensure_identity()
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "cryptography_unavailable", "error": public_error(exc)})
            except ValueError:
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 신원 키를 확인하지 못했습니다."})
            if self._rate_limited(f"pair:ip:{client_ip}"):
                return self._reply(handler, 429, {"ok": False, "reason": "rate_limited", "error": "잠시 후 다시 시도하세요."})
            self.prune()
            if (not self.code or self._mono() >= self.code_until
                    or not isinstance(code, str) or not code.isascii()
                    or not hmac.compare_digest(code, self.code)):
                return self._reply(handler, 403, {"ok": False, "reason": "invalid_code", "error": "PC에서 새 연결 코드를 받은 뒤 입력하세요."})
            try:
                _, spki_der = _parse_p256_public_key(device_pub_raw)
            except ValueError:
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_device_pub", "error": "기기 공개키 형식이 올바르지 않습니다."})
            spki_hex = spki_der.hex()
            retired = []
            for existing in self.devices_state["devices"].values():
                if existing["revoked"] or not hmac.compare_digest(existing["device_pub"], spki_hex):
                    continue
                if not self.accounts or self._active(existing):
                    return self._reply(handler, 409, {"ok": False, "reason": "duplicate_device_pub", "error": "이미 등록된 기기입니다."})
                retired.append(existing)
            if client_nonce is not None and (not isinstance(client_nonce, str) or not NONCE_RE.fullmatch(client_nonce)):
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_nonce", "error": "인증 난수 형식이 올바르지 않습니다."})
            leaf_pin = self._active_leaf_pin()
            if not leaf_pin:
                return self._reply(handler, 503, {"ok": False, "reason": "missing_leaf_cert_pin", "error": "보안 연결 인증서를 확인할 수 없습니다."})
            try:
                if self.accounts:
                    who = self._account(self.code_member, self.owner)
                    if not who:
                        raise AccountError(401, "PC에서 다시 로그인하세요.")
                    member = Approval.capture(self.backend.session_manager, who, self.private,
                                              self.accounts.admin_group, self.code_member)
                    if self._mono() >= self.code_until or not self._account(member, self.owner):
                        raise AccountError(401, "PC에서 새 연결 코드를 받으세요.")
                else:
                    member = self.membership.member(handler)
                if not self.accounts and self.code_member is not None:
                    self.membership.require(self.code_member)
                    if member.target != self.code_member.target:
                        raise AccountError(401, "PC와 같은 계정으로 로그인하세요.")
                account_scope = self._current_account_scope(member)
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "account_mismatch", "error": public_error(exc)})
            except (OSError, ValueError):
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})

            self.code = self.issue = ""
            self.code_member = None
            device_id = secrets.token_hex(16)
            entry = {
                "device_id": device_id,
                "device_pub": spki_hex,
                "account_scope": account_scope,
                "paired_at": self._clock(),
                "revoked": False,
                "revoked_at": 0,
                "session_token_hash": "",
                "session_expires_at": 0,
            }
            if self.accounts:
                entry["approval"] = member._asdict()
            devices = self.devices_state["devices"]
            for old in retired:
                devices[old["device_id"]] = dict(old, revoked=True, revoked_at=self._clock(),
                                                 session_token_hash="", session_expires_at=0)
            devices[device_id] = entry
            try:
                session_token, expires_at = self._issue_device_token(entry)
            except (OSError, ValueError):
                devices.pop(device_id)
                for old in retired:
                    devices[old["device_id"]] = old
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable",
                                                  "error": "기기 연결 정보를 저장하지 못했습니다."})
            payload = {
                "ok": True,
                "pc_id": self.pc_id,
                "pc_identity_pub": self.pc_identity_pub,
                "device_id": device_id,
                "account_scope": account_scope,
                "session_token": session_token,
                "session_expires_at": expires_at,
                "leaf_cert_pin": leaf_pin,
            }
            if client_nonce is not None:
                server_nonce = self._store_challenge(device_id, account_scope)
                digest = _challenge_digest("RM-PC-V2", self.pc_id, account_scope, client_nonce, server_nonce, leaf_pin)
                payload["server_nonce"] = server_nonce
                payload["server_sig"] = _sign_digest(self._pc_priv, digest)
            return self._reply(handler, 200, payload)

    def auth_challenge(self, handler):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "휴대폰 화면에서 다시 요청하세요."})
        if not self.policy_ok:
            return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 읽지 못했습니다."})
        body = handler._meet_read_json(4096)
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        device_id = body.get("device_id")
        client_nonce = body.get("client_nonce")
        client_ip = handler.client_address[0] if getattr(handler, "client_address", None) else ""
        with self.lock:
            try:
                self._ensure_identity()
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "cryptography_unavailable", "error": public_error(exc)})
            except ValueError:
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 신원 키를 확인하지 못했습니다."})
            if self._rate_limited(f"ip:{client_ip}") or (isinstance(device_id, str) and self._rate_limited(f"ipdev:{client_ip}:{device_id}")):
                return self._reply(handler, 429, {"ok": False, "reason": "rate_limited", "error": "잠시 후 다시 시도하세요."})
            if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_device_id", "error": "기기 정보를 확인하세요."})
            if not isinstance(client_nonce, str) or not NONCE_RE.fullmatch(client_nonce):
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_nonce", "error": "인증 난수 형식이 올바르지 않습니다."})
            entry = self.devices_state["devices"].get(device_id)
            if entry is None:
                return self._reply(handler, 401, {"ok": False, "reason": "unknown_device", "error": "PC에서 이 기기를 다시 연결하세요."})
            if entry.get("revoked"):
                return self._reply(handler, 401, {"ok": False, "reason": "revoked", "error": "PC에서 이 기기 연결을 해제했습니다."})
            try:
                member = self._registered_member(entry, handler)
                account_scope = self._current_account_scope(member)
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "account_mismatch", "error": public_error(exc)})
            except (OSError, ValueError):
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
            if not hmac.compare_digest(entry.get("account_scope", ""), account_scope):
                return self._reply(handler, 401, {"ok": False, "reason": "account_mismatch", "error": "PC 계정이 변경되어 기존 연결을 중단했습니다."})
            leaf_pin = self._active_leaf_pin()
            if not leaf_pin:
                return self._reply(handler, 503, {"ok": False, "reason": "missing_leaf_cert_pin", "error": "보안 연결 인증서를 확인할 수 없습니다."})
            server_nonce = self._store_challenge(device_id, account_scope)
            digest = _challenge_digest("RM-PC-V2", self.pc_id, account_scope, client_nonce, server_nonce, leaf_pin)
            server_sig = _sign_digest(self._pc_priv, digest)
            return self._reply(handler, 200, {
                "ok": True,
                "pc_id": self.pc_id,
                "pc_identity_pub": self.pc_identity_pub,
                "account_scope": account_scope,
                "server_nonce": server_nonce,
                "server_sig": server_sig,
                "leaf_cert_pin": leaf_pin,
            })

    def auth_token(self, handler):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "휴대폰 화면에서 다시 요청하세요."})
        if not self.policy_ok:
            return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 읽지 못했습니다."})
        body = handler._meet_read_json(4096)
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        device_id = body.get("device_id")
        server_nonce = body.get("server_nonce")
        device_sig = body.get("device_sig")
        client_ip = handler.client_address[0] if getattr(handler, "client_address", None) else ""
        with self.lock:
            try:
                self._ensure_identity()
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "cryptography_unavailable", "error": public_error(exc)})
            except ValueError:
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 신원 키를 확인하지 못했습니다."})
            if self._rate_limited(f"token:ip:{client_ip}") or (isinstance(device_id, str) and self._rate_limited(f"token:ipdev:{client_ip}:{device_id}")):
                return self._reply(handler, 429, {"ok": False, "reason": "rate_limited", "error": "잠시 후 다시 시도하세요."})
            if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_device_id", "error": "기기 정보를 확인하세요."})
            leaf_pin = self._active_leaf_pin()
            if not leaf_pin:
                return self._reply(handler, 503, {"ok": False, "reason": "missing_leaf_cert_pin", "error": "보안 연결 인증서를 확인할 수 없습니다."})
            challenge = self._pop_challenge(server_nonce, device_id)
            if challenge is None:
                return self._reply(handler, 401, {"ok": False, "reason": "invalid_nonce", "error": "인증 요청이 만료되었거나 이미 사용되었습니다."})
            entry = self.devices_state["devices"].get(device_id)
            if entry is None:
                return self._reply(handler, 401, {"ok": False, "reason": "unknown_device", "error": "PC에서 이 기기를 다시 연결하세요."})
            if entry.get("revoked"):
                return self._reply(handler, 401, {"ok": False, "reason": "revoked", "error": "PC에서 이 기기 연결을 해제했습니다."})
            try:
                member = self._registered_member(entry, handler)
                account_scope = self._current_account_scope(member)
            except AccountError as exc:
                return self._reply(handler, exc.status, {"ok": False, "reason": "account_mismatch", "error": public_error(exc)})
            except (OSError, ValueError):
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
            if (not hmac.compare_digest(challenge["account_scope"], account_scope)
                    or not hmac.compare_digest(entry.get("account_scope", ""), account_scope)):
                return self._reply(handler, 401, {"ok": False, "reason": "account_mismatch", "error": "PC 계정이 변경되어 기존 연결을 중단했습니다."})
            pub, _ = _parse_p256_public_key(entry["device_pub"])
            digest = _challenge_digest("RM-DEV-V2", self.pc_id, device_id, account_scope, server_nonce, leaf_pin)
            if not _verify_digest(pub, device_sig, digest):
                return self._reply(handler, 401, {"ok": False, "reason": "invalid_signature", "error": "기기 서명을 확인하지 못했습니다."})
            try:
                session_token, expires_at = self._issue_device_token(entry)
            except (OSError, ValueError):
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 갱신하지 못했습니다."})
            return self._reply(handler, 200, {
                "ok": True,
                "pc_id": self.pc_id,
                "device_id": device_id,
                "account_scope": account_scope,
                "session_token": session_token,
                "session_expires_at": expires_at,
            })

    def logout_device(self, handler, token: str):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "휴대폰 화면에서 다시 요청하세요."})
        if not self.policy_ok:
            return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 저장소를 읽지 못했습니다."})
        header_device_id = handler.headers.get("X-Device-Id", "")
        body = handler._meet_read_json(4096)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        target_device_id = body.get("device_id") or header_device_id
        client_ip = handler.client_address[0] if getattr(handler, "client_address", None) else ""
        with self.lock:
            if self._rate_limited(f"logout:ip:{client_ip}") or (isinstance(target_device_id, str) and target_device_id and self._rate_limited(f"logout:ipdev:{client_ip}:{target_device_id}")):
                return self._reply(handler, 429, {"ok": False, "reason": "rate_limited", "error": "잠시 후 다시 시도하세요."})
            if token and header_device_id:
                if body.get("device_id") and body.get("device_id") != header_device_id:
                    return self._reply(handler, 403, {"ok": False, "reason": "device_mismatch", "error": "다른 기기는 해제할 수 없습니다."})
                auth, err = self._authenticate(handler)
                if err is not None:
                    return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
                self.revoke_device(auth[0]["device_id"])
                return self._reply(handler, 200, {"ok": True})

            server_nonce = body.get("server_nonce")
            device_sig = body.get("device_sig")
            if isinstance(target_device_id, str) and DEVICE_ID_RE.fullmatch(target_device_id) and server_nonce and device_sig:
                try:
                    self._ensure_identity()
                except AccountError as exc:
                    return self._reply(handler, exc.status, {"ok": False, "reason": "cryptography_unavailable", "error": public_error(exc)})
                except ValueError:
                    return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "기기 신원 키를 확인하지 못했습니다."})
                leaf_pin = self._active_leaf_pin()
                if not leaf_pin:
                    return self._reply(handler, 503, {"ok": False, "reason": "missing_leaf_cert_pin", "error": "보안 연결 인증서를 확인할 수 없습니다."})
                challenge = self._pop_challenge(server_nonce, target_device_id)
                if challenge is None:
                    return self._reply(handler, 401, {"ok": False, "reason": "invalid_nonce", "error": "인증 요청이 만료되었거나 이미 사용되었습니다."})
                entry = self.devices_state["devices"].get(target_device_id)
                if entry is None or entry.get("revoked"):
                    return self._reply(handler, 401, {"ok": False, "reason": "revoked", "error": "PC에서 이 기기 연결을 해제했습니다."})
                try:
                    member = self._registered_member(entry, handler)
                    account_scope = self._current_account_scope(member)
                except AccountError as exc:
                    return self._reply(handler, exc.status, {"ok": False, "reason": "account_mismatch", "error": public_error(exc)})
                except (OSError, ValueError):
                    return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
                if not hmac.compare_digest(entry.get("account_scope", ""), account_scope):
                    return self._reply(handler, 401, {"ok": False, "reason": "account_mismatch", "error": "PC 계정이 변경되어 기존 연결을 중단했습니다."})
                pub, _ = _parse_p256_public_key(entry["device_pub"])
                digest = _challenge_digest("RM-LOGOUT-V2", self.pc_id, target_device_id, account_scope, server_nonce, leaf_pin)
                if not _verify_digest(pub, device_sig, digest):
                    return self._reply(handler, 401, {"ok": False, "reason": "invalid_signature", "error": "기기 서명을 확인하지 못했습니다."})
                self.revoke_device(target_device_id)
                return self._reply(handler, 200, {"ok": True})

            return self._reply(handler, 401, {"ok": False, "reason": "unauthorized", "error": "기기 인증을 확인하세요."})

    def open_web_session(self, handler):
        if not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "휴대폰 화면에서 다시 요청하세요."})
        with self.lock:
            auth_info, err = self._authenticate(handler)
            if err is not None:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, _ = auth_info
            device_id, token = entry["device_id"], secrets.token_urlsafe(32)
            self.end_web_session(device_id)
            self._web_sessions[device_id] = (
                self._hash_token(token), int(entry["session_expires_at"]), secrets.token_urlsafe(24),
                secrets.token_hex(16))
        cookie = f"{WEB_COOKIE}={device_id}.{token}; Path=/; HttpOnly; Secure; SameSite=Strict"
        return self._reply(handler, 200, {"ok": True}, {"Set-Cookie": cookie})

    def web_session(self, value: str, handler=None):
        device_id, _, token = value.partition(".")
        record = self._web_sessions.get(device_id)
        if not record or not token.isascii() or not hmac.compare_digest(self._hash_token(token), record[0]):
            return None, None, (401, "휴대폰에서 다시 연결하세요.")
        refused = self.web_refusal(device_id, record[3], handler)
        if not refused and handler is not None:
            handler.web_generation = record[3]
        return (None, None, refused) if refused else (device_id, record[2], None)

    def web_refusal(self, device_id: str, generation=None, handler=None):
        if not self.policy_ok:
            return 503, "기기 저장소를 읽지 못했습니다."
        entry = self.devices_state["devices"].get(device_id)
        record = self._web_sessions.get(device_id)
        if (self.closed or (self.listener is not None and not self.listener_enabled)
                or entry is None or entry.get("revoked")):
            return 401, "PC에서 이 기기 연결을 해제했습니다."
        if record is None or self._clock() >= record[1] or (generation and record[3] != generation):
            return 401, "세션이 만료되었습니다. 휴대폰에서 다시 연결하세요."
        try:
            scope = self._current_account_scope(self._registered_member(entry, handler))
        except AccountError as exc:
            return exc.status, public_error(exc)
        except (OSError, ValueError):
            return 503, "이 PC의 녹음 보관함을 확인할 수 없습니다."
        if not hmac.compare_digest(entry.get("account_scope", ""), scope):
            return 401, "PC 계정이 변경되어 기존 연결을 중단했습니다."
        return None

    def end_web_session(self, device_id: str, generation=None) -> None:
        with self.lock:
            record = self._web_sessions.get(device_id)
            if record and (not generation or record[3] == generation):
                del self._web_sessions[device_id]
                if self.sockets:
                    uid = self.devices_state["devices"][device_id].get("approval", {}).get("target", device_id)
                    self.sockets.close_session(uid, record[3])

    def _authenticate(self, handler):
        if not self.policy_ok:
            return None, (503, "device_store_unavailable", "기기 저장소를 읽지 못했습니다.")
        if self.listener is not None and (not self.listener_enabled or handler.server is not self.listener.http):
            return None, (401, "session_expired", "휴대폰 수신이 켜져 있는지 확인하고 다시 연결하세요.")
        device_id = handler.headers.get("X-Device-Id", "")
        bearer = _extract_bearer(handler.headers)
        if device_id and bearer:
            entry = self.devices_state["devices"].get(device_id)
            if entry is None:
                return None, (401, "unknown_device", "PC에서 이 기기를 다시 연결하세요.")
            if entry["revoked"]:
                return None, (401, "revoked", "PC에서 이 기기 연결을 해제했습니다.")
            try:
                member = self._registered_member(entry, handler)
            except AccountError as exc:
                return None, (exc.status, "account_mismatch", public_error(exc))
            entry, err = self._verify_device_session(device_id, bearer, member)
            if err is not None:
                return None, err
            return (entry, member), None
        return None, (401, "unauthorized", "PC에서 이 기기를 다시 연결하세요.")

    def route(self, handler, path, params):
        write = handler.command == "POST"
        if write and not handler._meet_write_allowed():
            return self._reply(handler, 403, {"ok": False, "reason": "forbidden", "error": "휴대폰 화면에서 다시 요청하세요."})
        if not write and handler.command != "GET":
            return self._reply(handler, 404, {"ok": False, "reason": "not_found", "error": "경로를 찾을 수 없습니다."})
        if write and path == "/logout":
            return self.logout_device(handler, _extract_bearer(handler.headers))
        with self.lock:
            auth_info, err = self._authenticate(handler)
            if err is not None:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, member = auth_info
        if path == "/upload" and write:
            return self.upload(handler, params)
        if path == "/recording/chunks" and write:
            return self.recording_chunks(handler, params)
        body = {}
        if write and path in {"/recording/start", "/recording/stop"}:
            body = handler._meet_read_json(4096)
        if path == "/recording/start" and write:
            return self._recording_start_locked(handler, body)
        with self.lock:
            auth_info, err = self._authenticate(handler)
            if err is not None:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, member = auth_info
            if path == "/recording/receipts" and not write:
                return self._recording_receipts_locked(handler, params, entry)
            if path == "/recording/stop" and write:
                return self._recording_stop_locked(handler, body, entry, member)
            if path == "/recordings" and not write:
                try:
                    scope = self._current_account_scope(member)
                except (OSError, ValueError):
                    return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
                payload = {"ok": True, "scope": scope, "pc_id": self.pc_id,
                           "device_id": entry["device_id"],
                           "session_expires_at": int(entry.get("session_expires_at", 0))}
                return self._reply(handler, 200, payload)
            if path == "/upload-status" and not write:
                key = (params.get("upload_key") or [""])[0].lower()
                if not UUID_RE.fullmatch(key):
                    return self._reply(handler, 400, {"ok": False, "reason": "invalid_upload", "error": "업로드 키를 확인하세요."})
                key = self._upload_key(entry, key)
                for row in self._upload_rows(key):
                    if row["session_id"] in self.private or not self._owns_input(entry, row["session_id"]):
                        return self._reply(handler, 404, {"ok": False, "reason": "pc_only_excluded", "error": "회의를 찾을 수 없습니다."})
                    try:
                        state = self._upload_state(handler, key, row["session_id"])
                    except OSError:
                        return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "올리기 기록을 읽지 못했습니다."})
                    if state == "received":
                        return self._reply(handler, 200, {"ok": True, "reason": "found", "session_id": row["session_id"]})
                existing = self.devices_state.get("uploads", {}).get(key)
                if existing is None:
                    return self._reply(handler, 200, {"ok": True, "reason": "not_found", "session_id": None})
                try:
                    current_scope = self._current_account_scope(member)
                except (OSError, ValueError):
                    return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
                if existing.get("account_scope") != current_scope:
                    return self._reply(handler, 401, {"ok": False, "reason": "account_mismatch", "error": "다른 계정의 녹음은 접근할 수 없습니다."})
                if existing.get("pc_only") or not self._owns_input(entry, existing["session_id"]):
                    return self._reply(handler, 404, {"ok": False, "reason": "pc_only_excluded", "error": "회의를 찾을 수 없습니다."})
                return self._reply(handler, 200, {"ok": True, "reason": "not_found", "session_id": None})
            return self._reply(handler, 404, {"ok": False, "reason": "not_found", "error": "경로를 찾을 수 없습니다."})

    def upload(self, handler, params):
        key = (params.get("upload_key") or [""])[0].lower()
        mime = (params.get("mime_type") or [""])[0]
        if (not UUID_RE.fullmatch(key)
                or mime not in {"audio/mp4", "audio/mpeg", "audio/wav", "audio/ogg", "audio/flac", "audio/aac", "audio/webm"}
                or handler.headers.get_content_type() != "application/octet-stream"):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_upload", "error": "지원하는 녹음 파일을 선택하세요."})
        query = {k: v for k, v in params.items()
                 if k in {"title", "meeting_date", "time_zone", "speech_language", "mime_type"}}
        handler.mobile_reply = True
        data = handler._meet_read_body(MOBILE_UPLOAD_MAX)
        if data is None:
            return handler._meet_write_body_unread("녹음 파일의 크기를 확인하세요.")
        with self.lock:
            auth_info, err = self._authenticate(handler)
            if err is not None:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, member = auth_info
            key = self._upload_key(entry, key)
            query["upload_key"] = [MOBILE_UPLOAD + key]
            try:
                scope = self._current_account_scope(member)
            except (OSError, ValueError):
                return self._reply(handler, 503, {"ok": False, "reason": "device_store_unavailable", "error": "이 PC의 녹음 보관함을 확인할 수 없습니다."})
            for row in self._upload_rows(key):
                sid = row["session_id"]
                if sid in self.private or not self._owns_input(entry, sid):
                    return self._reply(handler, 404, {"ok": False, "reason": "pc_only_excluded", "error": "회의를 찾을 수 없습니다."})
                state = self._upload_state(handler, key, sid, data)
                if state == "mismatch":
                    return self._reply(handler, 409, {"ok": False, "block": "upload-mismatch",
                                                     "error": "이미 받은 음성과 다릅니다. 보낼 파일을 확인하세요."})
                if state == "received":
                    self._remember_upload(key, scope, sid)
                    self._reply(handler, 200, {"ok": True, "session_id": sid, "deduplicated": True})
                    return sid
            recorded = self.devices_state.get("uploads", {}).get(key)
            if isinstance(recorded, dict) and recorded.get("account_scope") == scope:
                rec_sid = recorded.get("session_id")
                if rec_sid in self.private or recorded.get("pc_only") or not self._owns_input(entry, rec_sid):
                    return self._reply(handler, 404, {"ok": False, "reason": "pc_only_excluded", "error": "회의를 찾을 수 없습니다."})
            handler._handle_meet_upload(query, audio_bytes=data)
            current = self.devices_state["devices"][entry["device_id"]]
            for row in self._upload_rows(key):
                sid = row["session_id"]
                if sid not in self.private and self._owns_input(current, sid) and self._upload_state(handler, key, sid) == "received":
                    self._remember_upload(key, scope, sid)
                    return sid

    def _remember_upload(self, key, account_scope, session_id):
        uploads = self.devices_state["uploads"]
        record = {"account_scope": account_scope, "session_id": session_id, "pc_only": False}
        if uploads.get(key) != record:
            self._save_devices(uploads=uploads | {key: record})

    def remember_input(self, device_id, approval, sid):
        devices = self.devices_state["devices"]
        entry = devices[device_id]
        if entry["revoked"] or self._registered_member(entry) != approval:
            raise AccountError(401, "휴대폰에서 다시 연결하세요.")
        inputs = approval.inputs
        previous = entry.get("issued_input")
        manager = self.backend.session_manager
        if (previous and inputs and inputs[-1] == previous and previous not in manager.list_sessions(ids_only=True)
                and not any(row["session_id"] == previous for row in manager.list_trash())):
            inputs = inputs[:-1]
        updated = approval._replace(inputs=[*inputs, sid])
        candidate = dict(entry, approval=updated._asdict(), issued_input=sid)
        self._save_devices(devices=devices | {device_id: candidate})
        return updated

    @staticmethod
    def _recording_key_to_uuid(recording_key: str) -> str:
        return (f"{recording_key[:8]}-{recording_key[8:12]}-{recording_key[12:16]}-"
                f"{recording_key[16:20]}-{recording_key[20:]}")

    @staticmethod
    def _recording_scoped_key(handler, entry, recording_key: str) -> str:
        principal = handler._meet_device_principal()
        return hashlib.sha256(f"{principal}:mobile:{entry['device_id']}:{recording_key}".encode()).hexdigest()

    def _recording_session_for(self, handler, sid, recording_key, entry):
        if not isinstance(recording_key, str) or not HEX32_RE.fullmatch(recording_key):
            return None, (400, "invalid_recording_key", "녹음 식별자를 확인하세요.")
        if not isinstance(sid, str) or not sid or sid in self.private:
            return None, (404, "pc_only_excluded", "회의를 찾을 수 없습니다.")
        session = self.backend.session_manager.get_session_for_write(sid)
        if session is None or not self._can_view(session) or not self._owns_input(entry, sid):
            return None, (404, "pc_only_excluded", "회의를 찾을 수 없습니다.")
        expected = self._recording_scoped_key(handler, entry, recording_key)
        actual = str(getattr(session, "device_recording_key", "") or "")
        if not actual or not hmac.compare_digest(actual, expected):
            return None, (404, "pc_only_excluded", "회의를 찾을 수 없습니다.")
        return session, None

    def _recording_start_locked(self, handler, body):
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        recording_key = body.get("recording_key")
        if not isinstance(recording_key, str) or not HEX32_RE.fullmatch(recording_key):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_recording_key", "error": "녹음 식별자가 올바르지 않습니다."})
        mime = body.get("mime_type") or "audio/wav"
        if mime != "audio/wav":
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_mime", "error": "지원하지 않는 녹음 형식입니다."})
        manager = self.backend.session_manager
        with manager.device_start_lock, self.lock:
            auth_info, err = self._authenticate(handler)
            if err:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, _ = auth_info
            scoped_key = self._recording_scoped_key(handler, entry, recording_key)
            try:
                bound_sid = manager.device_binding_path(scoped_key).read_text(encoding="utf-8")
            except FileNotFoundError:
                bound_sid = None
            sid = bound_sid
            if sid is None:
                sid = next((s.session_id for s in manager.sessions.copy().values()
                            if getattr(s, "device_recording_key", "") == scoped_key), None)
            if sid is not None:
                existing = manager.get_session_for_write(sid)
                if existing is None:
                    from realminute.recording.inputs import _trash_candidates_for
                    try:
                        trashed = _trash_candidates_for(manager.base_dir / "_trash", sid)
                    except OSError:
                        trashed = []
                    if trashed:
                        return self._reply(handler, 410, {"ok": False, "reason": "trashed", "error": "연결한 회의가 휴지통으로 이동했습니다."})
                    try:
                        manager.device_binding_path(scoped_key).unlink(missing_ok=True)
                    except OSError:
                        pass
                else:
                    if (existing.session_id in self.private or not self._can_view(existing)
                            or not self._owns_input(entry, existing.session_id)
                            or existing.device_recording_key != scoped_key):
                        return self._reply(handler, 404, {"ok": False, "reason": "pc_only_excluded", "error": "회의를 찾을 수 없습니다."})
                    if bound_sid is None:
                        manager.bind_device_key(existing)
                    return self._reply(handler, 200, {
                        "ok": True,
                        "session_id": existing.session_id,
                        "status": existing.status,
                    })
            start_body = {"mime_type": "audio/wav"}
            for field in ("recording_started_at", "meeting_date", "time_zone", "title", "speech_language"):
                if field in body and body[field] is not None:
                    start_body[field] = body[field]
            handler.mobile_reply = True
            return handler._meet_start_recording(self.backend, start_body, scoped_key)

    def recording_chunks(self, handler, params):
        if handler.headers.get_content_type() != "application/octet-stream":
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_bundle", "error": "조각 형식을 확인하세요."})
        sid = (params.get("session_id") or [""])[0]
        recording_key = (params.get("recording_key") or [""])[0]
        first_raw = (params.get("first_seq") or [""])[0]
        sizes_raw = (params.get("sizes") or [""])[0]
        if not (first_raw.isascii() and first_raw.isdigit()):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_seq", "error": "조각 번호가 올바르지 않습니다."})
        first_seq = int(first_raw)
        size_parts = [p for p in sizes_raw.split(",") if p]
        if not size_parts or len(size_parts) > MOBILE_CHUNK_MAX_COUNT:
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_bundle", "error": "조각 크기를 확인하세요."})
        sizes = []
        for part in size_parts:
            if not (part.isascii() and part.isdigit()):
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_bundle", "error": "조각 크기를 확인하세요."})
            val = int(part)
            if val <= 0 or val > MOBILE_CHUNK_BUNDLE_MAX:
                return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_bundle", "error": "조각 크기를 확인하세요."})
            sizes.append(val)
        expected_total = sum(sizes)
        if expected_total > MOBILE_CHUNK_BUNDLE_MAX:
            return self._reply(handler, 413, {"ok": False, "reason": "chunk_too_large", "error": "한 번에 올릴 수 있는 크기를 넘었습니다."})
        handler.mobile_reply = True
        data = handler._meet_read_body(MOBILE_CHUNK_BUNDLE_MAX)
        if data is None:
            return handler._meet_write_body_unread("한 번에 올릴 수 있는 크기를 넘었습니다.")
        if len(data) != expected_total:
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_bundle", "error": "조각 길이가 맞지 않습니다."})
        with self.lock:
            auth_info, err = self._authenticate(handler)
            if err is not None:
                return self._reply(handler, err[0], {"ok": False, "reason": err[1], "error": err[2]})
            entry, _ = auth_info
            session, serr = self._recording_session_for(handler, sid, recording_key, entry)
            if serr is not None:
                return self._reply(handler, serr[0], {"ok": False, "reason": serr[1], "error": serr[2]})
            offset = 0
            last_res = {}
            any_dedup = False
            any_recovered = False
            any_stopped = False
            for idx, chunk_len in enumerate(sizes):
                chunk = data[offset:offset + chunk_len]
                offset += chunk_len
                res = session.append_chunk_checked(chunk, seq=first_seq + idx, recover_auto_stop=True)
                last_res = res
                if res.get("damaged"):
                    return self._reply(handler, 409, {
                        "ok": False, "block": "audio-damaged", "session_id": sid,
                        "error": res.get("error") or "녹음 파일 일부가 손상되었습니다.",
                        "bytes_written": res.get("bytes_written"),
                        "chunks_received": res.get("chunks_received"),
                        "expected_seq": res.get("expected_seq"),
                        "missing": res.get("missing"),
                    })
                if res.get("rejected"):
                    return self._reply(handler, 400, {
                        "ok": False, "block": "chunk-seq-out-of-range", "session_id": sid,
                        "error": res.get("error") or "거절: 조각 번호가 범위를 벗어났습니다.",
                        "bytes_written": res.get("bytes_written"),
                        "chunks_received": res.get("chunks_received"),
                        "expected_seq": res.get("expected_seq"),
                        "missing": res.get("missing"),
                    })
                if res.get("conflict") and not res.get("stopped"):
                    return self._reply(handler, 409, {
                        "ok": False, "block": "chunk-conflict", "session_id": sid,
                        "error": "같은 번호에 다른 음성이 왔습니다.",
                        "bytes_written": res.get("bytes_written"),
                        "chunks_received": res.get("chunks_received"),
                        "expected_seq": res.get("expected_seq"),
                        "missing": res.get("missing"),
                    })
                if res.get("stopped") and not res.get("dedup") and not res.get("recovered"):
                    return self._reply(handler, 409, {
                        "ok": False, "block": "session-completed", "session_id": sid,
                        "error": "이미 끝난 녹음입니다.",
                        "bytes_written": res.get("bytes_written"),
                        "chunks_received": res.get("chunks_received"),
                        "expected_seq": res.get("expected_seq"),
                        "missing": res.get("missing"),
                    })
                any_dedup = any_dedup or bool(res.get("dedup"))
                any_recovered = any_recovered or bool(res.get("recovered"))
                any_stopped = any_stopped or bool(res.get("stopped"))
            payload = {
                "ok": True,
                "session_id": sid,
                "bytes_written": last_res.get("bytes_written", session.bytes_written),
                "chunks_received": last_res.get("chunks_received", session.chunks_received),
                "expected_seq": last_res.get("expected_seq"),
                "missing": last_res.get("missing", []),
            }
            if any_dedup:
                payload["dedup"] = True
            if any_recovered:
                payload["recovered"] = True
            if any_stopped:
                payload["stopped"] = True
            return self._reply(handler, 200, payload)

    def _recording_receipts_locked(self, handler, params, entry):
        sid = (params.get("session_id") or [""])[0]
        recording_key = (params.get("recording_key") or [""])[0]
        session, serr = self._recording_session_for(handler, sid, recording_key, entry)
        if serr is not None:
            return self._reply(handler, serr[0], {"ok": False, "reason": serr[1], "error": serr[2]})
        info = session.device_receipts()
        return self._reply(handler, 200, {
            "ok": True,
            "session_id": sid,
            "receipts": info["receipts"],
            "complete": info["complete"],
            "status": info["status"],
        })

    def _recording_stop_locked(self, handler, body, entry, member):
        if not isinstance(body, dict):
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_request", "error": "요청 형식이 올바르지 않습니다."})
        sid = body.get("session_id")
        recording_key = body.get("recording_key")
        session, serr = self._recording_session_for(handler, sid, recording_key, entry)
        if serr is not None:
            return self._reply(handler, serr[0], {"ok": False, "reason": serr[1], "error": serr[2]})
        chunk_total = body.get("chunk_total")
        if type(chunk_total) is not int or chunk_total < 0 or chunk_total > 100000:
            return self._reply(handler, 400, {"ok": False, "reason": "invalid_chunk_total", "error": "조각 총수를 확인하세요."})
        stop_body = {"session_id": sid, "chunk_total": chunk_total}
        if "duration_seconds" in body and body["duration_seconds"] is not None:
            stop_body["duration_seconds"] = body["duration_seconds"]
        handler.mobile_reply = True
        handler._handle_meet_stop(body=stop_body)
        if (session.session_id not in self.private
                and session.status == "completed"
                and session.client_finalized
                and not session.audio_damaged):
            clip_uuid = self._upload_key(entry, self._recording_key_to_uuid(recording_key))
            mobile_key = MOBILE_UPLOAD + clip_uuid
            with session._lock:
                if not session.upload_key:
                    session.upload_key = mobile_key
                    session._save_metadata()
            if session.upload_key == mobile_key:
                try:
                    scope = self._current_account_scope(member)
                except (OSError, ValueError):
                    return
                self._remember_upload(clip_uuid, scope, sid)
