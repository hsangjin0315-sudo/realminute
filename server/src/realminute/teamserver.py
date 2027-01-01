"""A team server to run as it is: `python3 -m realminute.teamserver`.

Two authentication modes are supported (`REALMINUTE_AUTH_MODE`):
  proxy (default)  A reverse proxy authenticates each request (for example oauth2-proxy) and sets
                   identity headers plus X-RealMinute-Proxy-Secret.
  local            Built-in invite-only accounts stored in `<data>/_auth/accounts.sqlite`.
                   HTTPS is required for non-loopback deployments (desktop, iOS, and browser mic).

Environment:
  REALMINUTE_AUTH_MODE        proxy (default) or local
  REALMINUTE_PROXY_SECRET     proxy mode only, required, at least 32 characters
  REALMINUTE_USER_HEADER      proxy mode, default X-Auth-Request-User
  REALMINUTE_EMAIL_HEADER     proxy mode, default X-Auth-Request-Email
  REALMINUTE_NAME_HEADER      proxy mode, default X-Auth-Request-Preferred-Username
  REALMINUTE_GROUPS_HEADER    proxy mode, comma-separated, default X-Auth-Request-Groups
  REALMINUTE_ADMIN_GROUPS     comma-separated groups that manage grants and read the audit log
  REALMINUTE_APPROVER_GROUPS  comma-separated; naming any requires approval before confirming
  REALMINUTE_LOGOUT_URL       proxy mode sign-out address, default /oauth2/sign_out
  REALMINUTE_TRUST_PROXY      local mode, set to 1 only behind a trusted reverse proxy
  REALMINUTE_TRUST_PROXY_HOPS local mode, number of trusted proxy hops for X-Forwarded-For (default 1)
  REALMINUTE_ALLOW_PLAIN_HTTP local mode, set to 1 to allow a --host that is not loopback
  REALMINUTE_ALLOW_WEB_SETUP  local mode, set to 1 to write a one-time /setup link to <data>/_auth/setup-link.txt when 0 users exist
  REALMINUTE_SMTP_HOST        local mode, mail server for password reset links; unset turns reset by mail off
  REALMINUTE_SMTP_PORT        default 465 (TLS); any other port must offer STARTTLS
  REALMINUTE_SMTP_USER        with REALMINUTE_SMTP_PASSWORD, only when the mail server asks for a sign-in
  REALMINUTE_MAIL_FROM        sender address, required with REALMINUTE_SMTP_HOST
  REALMINUTE_PUBLIC_URL       https://name[:port] that reset links open, required with REALMINUTE_SMTP_HOST
  REALMINUTE_DATA_DIR         local mode account storage root (defaults to MINUTES_RECORDINGS_DIR)
  REALMINUTE_DEVELOPER        set to 1 to show server paths and commands to administrators
  REALMINUTE_WEB_DIR          the built web app, default apps/web/dist of this checkout
  MINUTES_RECORDINGS_DIR      where meetings are kept
"""
from __future__ import annotations

import argparse
import functools
import getpass
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Collection, Literal
from urllib.parse import parse_qs, quote, unquote, urlparse

from realminute import access, backup_service, fields, live, markdown_html, reference_consent, source_index, web
from realminute.fileio import atomic_write_text
from realminute.intake import intake_config
from realminute.recording.config import set_host_paths
from realminute.accounts import (
    DEFAULT_INVITE_TTL_SEC,
    MAIL_ACTOR,
    MAX_ROLLING_SESSION_AGE,
    AccountError,
    AccountStore,
    ConflictError,
    InvalidCredentialsError,
    InvalidTokenError,
    RateLimiter,
    ScryptBusyError,
    normalize_email,
)
from realminute.browser_origin import browser_origin_allowed
from realminute.failure_cause import public_error

_LOG = logging.getLogger(__name__)
SECRET_HEADER = "X-RealMinute-Proxy-Secret"
SECRET_MIN = 32
HTTPS_COOKIE = "__Host-rm_session"
HTTP_COOKIE = "rm_session"
HTTPS_DEVICE_COOKIE = "__Host-rm_device"
HTTP_DEVICE_COOKIE = "rm_device"
DEVICE_TTL_SEC = 90 * 24 * 3600
DEVICE_ACCOUNTS = 5
_DEVICE_ENTRY_RE = re.compile(r"[A-Za-z0-9_-]{16,32}\.[0-9a-f]{64}")
_SETUP_LINK = "setup-link.txt"
_AUTH_MODES = ("proxy", "local")
_TYPES = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2",
          ".wasm": "application/wasm", ".md": "text/plain; charset=utf-8"}
PAGE_CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; object-src 'none'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
            "media-src 'self' blob:; worker-src 'self' blob:; "
            "frame-ancestors 'none'; base-uri 'none'")
_CSP_ORIGIN_RE = re.compile(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?(?=/|\Z)")
_FORM_MAX_BYTES = 16 * 1024
_JSON_MAX_BYTES = 64 * 1024
_REFUSED_BODY_MAX_BYTES = 100 * 1024 * 1024
_PUBLIC_URL_RE = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*(?::[0-9]{1,5})?", re.IGNORECASE)
_MAIL_TIMEOUT_SEC = 15
_RESET_MAIL = """아래 링크를 열어 새 비밀번호를 정하세요. 링크는 60분 동안 한 번만 쓸 수 있습니다.

{link}

요청하지 않았다면 이 메일을 무시하세요. 비밀번호는 바뀌지 않습니다.
"""


def page_csp(mode: str, intake_url: str = "") -> str:
    parts = [PAGE_CSP]
    # Browsers apply form-action to redirects too, and a proxy's sign-out may end at the identity provider.
    if mode != "proxy":
        parts.append("form-action 'self'")
    intake_origin = _CSP_ORIGIN_RE.match(intake_url)
    if intake_origin:
        parts.append(f"connect-src 'self' {intake_origin.group()}")
    return "; ".join(parts)


def _is_public_asset(name: str) -> bool:
    return name in ("meetings-app.js", "meetings-app.css") or (
        name.startswith("meetings-font-") and name.endswith(".woff2"))


class _NoPhotos:
    """Meeting photos need an image library this server does not ship."""

    PHOTO_MAX_BYTES = 40 * 1024 * 1024

    class PhotoError(Exception):
        pass

    def list_photos(self, _session_dir):
        return []

    def photo_paths(self, _session_dir):
        return []

    def photo_path(self, _session_dir, _name):
        return None

    def save_photo(self, *_args):
        raise self.PhotoError("이 서버에서는 사진을 올릴 수 없습니다. 첨부 파일로 올려 주세요.")

    def delete_photo(self, *_args):
        raise self.PhotoError("이 서버에는 사진이 없습니다.")

    def invalidate_hwpx(self, _session_dir):
        pass


class _SocketRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_session: dict[tuple[str, str], set[live.Conn]] = {}

    def register(self, user_id: str, session_id: str, conn: live.Conn) -> None:
        with self._lock:
            self._by_session.setdefault((user_id, session_id), set()).add(conn)

    def unregister(self, user_id: str, session_id: str, conn: live.Conn) -> None:
        key = (user_id, session_id)
        with self._lock:
            bucket = self._by_session.get(key)
            if bucket is not None:
                bucket.discard(conn)
                if not bucket:
                    self._by_session.pop(key, None)

    def close_session(self, user_id: str, session_id: str) -> None:
        with self._lock:
            conns = list(self._by_session.pop((user_id, session_id), ()))
        for conn in conns:
            conn.shutdown()

    def close_all(self) -> None:
        with self._lock:
            conns = [conn for bucket in self._by_session.values() for conn in bucket]
            self._by_session.clear()
        for conn in conns:
            conn.shutdown()

    def close_user(self, user_id: str) -> None:
        conns: list[live.Conn] = []
        with self._lock:
            keys = [key for key in self._by_session if key[0] == user_id]
            for key in keys:
                conns.extend(self._by_session.pop(key, ()))
        for conn in conns:
            conn.shutdown()


class _BodyError(ValueError):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _bool_env(environ, name: str) -> bool:
    return environ.get(name, "").strip() == "1"


def _mail_settings(environ) -> dict | None:
    host = environ.get("REALMINUTE_SMTP_HOST", "").strip()
    if not host:
        return None
    port = (environ.get("REALMINUTE_SMTP_PORT") or "465").strip()
    if not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
        raise ValueError("REALMINUTE_SMTP_PORT must be a port number")
    try:
        sender = Address(addr_spec=environ.get("REALMINUTE_MAIL_FROM", "").strip())
    except (ValueError, IndexError, MessageError):
        sender = None
    if sender is None or not sender.domain:
        raise ValueError("REALMINUTE_SMTP_HOST needs REALMINUTE_MAIL_FROM, one address such as no-reply@example.com")
    public_url = environ.get("REALMINUTE_PUBLIC_URL", "").strip()
    if not _PUBLIC_URL_RE.fullmatch(public_url):
        raise ValueError("REALMINUTE_SMTP_HOST needs REALMINUTE_PUBLIC_URL, such as https://realminute.example.com")
    return {"host": host, "port": int(port), "user": environ.get("REALMINUTE_SMTP_USER", "").strip(),
            "password": environ.get("REALMINUTE_SMTP_PASSWORD", ""), "from": sender, "public_url": public_url}


def _send_reset_mail(mail: dict, to: str, token: str) -> None:
    message = EmailMessage()
    message["Subject"] = "RealMinute 비밀번호 재설정"
    message["From"] = mail["from"]
    # Address refuses a string that names several recipients.
    message["To"] = Address(addr_spec=to)
    message.set_content(_RESET_MAIL.format(link=f"{mail['public_url']}/reset#token={token}"))
    context = ssl.create_default_context()
    if mail["port"] == 465:
        client = smtplib.SMTP_SSL(mail["host"], mail["port"], timeout=_MAIL_TIMEOUT_SEC, context=context)
    else:
        client = smtplib.SMTP(mail["host"], mail["port"], timeout=_MAIL_TIMEOUT_SEC)
    with client:
        if mail["port"] != 465:
            client.starttls(context=context)
        if mail["user"]:
            client.login(mail["user"], mail["password"])
        client.send_message(message)


def _mail_reset_link(store: AccountStore, mail: dict, recordings_dir: Path, email: str) -> None:
    try:
        asked = store.request_reset(email)
        if asked is None:
            return
        uid, address, token = asked
        try:
            _send_reset_mail(mail, address, token)
            result = "ok"
        except Exception as exc:
            store.revoke_reset(token)
            result = "failed"
            _LOG.warning("password reset mail not sent: %s", type(exc).__name__)
        access.audit(recordings_dir, MAIL_ACTOR, "auth/reset/mail", uid, result)
    except Exception as exc:
        _LOG.warning("password reset request not finished: %s", type(exc).__name__)


def settings_from(environ, *, no_login_data: Path | None = None) -> dict:
    developer = _bool_env(environ, "REALMINUTE_DEVELOPER")
    if no_login_data is not None and not developer:
        raise ValueError("--no-login is a developer tool; set REALMINUTE_DEVELOPER=1")
    mode = (environ.get("REALMINUTE_AUTH_MODE") or "proxy").strip().lower()
    if mode not in _AUTH_MODES:
        raise ValueError(f"REALMINUTE_AUTH_MODE must be one of {_AUTH_MODES}, got {mode!r}")

    web_dir = Path(environ.get("REALMINUTE_WEB_DIR")
                   or Path(__file__).resolve().parents[3] / "apps" / "web" / "dist")
    if not (web_dir / "meetings-app.js").is_file():
        raise ValueError(f"no built web app in {web_dir}; build apps/web or set REALMINUTE_WEB_DIR")

    if no_login_data is not None:
        return {"mode": "no-login", "developer": True, "secret": secrets.token_hex(32),
                "recordings_dir": no_login_data, "web_dir": web_dir, "admin_groups": [], "approver_groups": [],
                "trust_proxy": False, "logout_url": "/"}

    admin_groups = _split(environ.get("REALMINUTE_ADMIN_GROUPS", ""))
    approver_groups = _split(environ.get("REALMINUTE_APPROVER_GROUPS", ""))

    if mode == "proxy":
        secret = environ.get("REALMINUTE_PROXY_SECRET", "")
        if len(secret) < SECRET_MIN:
            raise ValueError(f"REALMINUTE_PROXY_SECRET must be at least {SECRET_MIN} characters")
        return {
            "mode": "proxy",
            "developer": developer,
            "secret": secret,
            "user_header": environ.get("REALMINUTE_USER_HEADER") or "X-Auth-Request-User",
            "email_header": environ.get("REALMINUTE_EMAIL_HEADER") or "X-Auth-Request-Email",
            "name_header": environ.get("REALMINUTE_NAME_HEADER") or "X-Auth-Request-Preferred-Username",
            "groups_header": environ.get("REALMINUTE_GROUPS_HEADER") or "X-Auth-Request-Groups",
            "admin_groups": admin_groups,
            "approver_groups": approver_groups,
            "logout_url": environ.get("REALMINUTE_LOGOUT_URL") or "/oauth2/sign_out",
            "web_dir": web_dir,
        }

    data_root = environ.get("REALMINUTE_DATA_DIR") or environ.get("MINUTES_RECORDINGS_DIR") or ""
    if not data_root:
        raise ValueError("local mode requires REALMINUTE_DATA_DIR or MINUTES_RECORDINGS_DIR")
    hops_raw = (environ.get("REALMINUTE_TRUST_PROXY_HOPS") or "1").strip()
    if not hops_raw.isdigit() or int(hops_raw) < 1:
        raise ValueError("REALMINUTE_TRUST_PROXY_HOPS must be a positive integer")
    return {
        "mode": "local",
        "developer": developer,
        "admin_groups": admin_groups or ["admin"],
        "approver_groups": approver_groups,
        "trust_proxy": _bool_env(environ, "REALMINUTE_TRUST_PROXY"),
        "trust_proxy_hops": int(hops_raw),
        "allow_web_setup": _bool_env(environ, "REALMINUTE_ALLOW_WEB_SETUP"),
        "allow_plain_http": _bool_env(environ, "REALMINUTE_ALLOW_PLAIN_HTTP"),
        "mail": _mail_settings(environ),
        "auth_dir": Path(data_root) / "_auth",
        "recordings_dir": Path(environ.get("MINUTES_RECORDINGS_DIR") or data_root),
        "web_dir": web_dir,
    }


def _header(handler, name: str) -> str:
    """The header's one value. A repeated header means something else also set it, so it counts for nothing."""
    values = handler.headers.get_all(name) or []
    if len(values) != 1:
        return ""
    try:
        return values[0].encode("latin-1").decode("utf-8").strip()
    except UnicodeError:
        return ""


def _has_duplicate_header(handler, name: str) -> bool:
    return len(handler.headers.get_all(name) or []) > 1


def _is_https(handler, trust_proxy: bool) -> bool:
    if trust_proxy:
        if _has_duplicate_header(handler, "X-Forwarded-Proto"):
            return False
        proto = _header(handler, "X-Forwarded-Proto").lower()
        if proto == "https":
            return True
        if proto == "http":
            return False
    return isinstance(getattr(handler, "connection", None), ssl.SSLSocket)


def _client_ip(handler, trust_proxy: bool, hops: int = 1) -> str:
    if trust_proxy and not _has_duplicate_header(handler, "X-Forwarded-For"):
        xff = _header(handler, "X-Forwarded-For")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if len(parts) >= hops:
                return parts[-hops]
    addr = getattr(handler, "client_address", None)
    return str(addr[0]) if addr else ""


Door = Literal["this_pc", "remote"]
_FORWARDING_HEADERS = ("forwarded", "x-real-ip")
_FUNNEL_HEADER = "Tailscale-Funnel-Request"


def door(headers, local_hosts: Collection[str], public_host: str = "") -> Door | None:
    hosts = headers.get_all("Host") or []
    if len(hosts) != 1 or headers.get(_FUNNEL_HEADER) is not None:
        return None
    host = hosts[0].lower()
    forwarded = any(name.lower().startswith("x-forwarded-") or name.lower() in _FORWARDING_HEADERS
                    for name in headers.keys())
    if host in local_hosts and not forwarded:
        return "this_pc"
    if (public_host and host.removesuffix(":443") == public_host
            and [value.strip().lower() for value in headers.get_all("X-Forwarded-Proto") or []] == ["https"]):
        return "remote"
    return None


def _strict_origin_ok(handler, trust_proxy: bool) -> bool:
    for name in ("Origin", "Sec-Fetch-Site", "Host", "X-Forwarded-Proto"):
        if _has_duplicate_header(handler, name):
            return False
    sec_fetch_raw = handler.headers.get("Sec-Fetch-Site")
    sec_fetch = sec_fetch_raw.strip() if sec_fetch_raw is not None else None
    if sec_fetch is not None and sec_fetch != "same-origin":
        return False
    origin_raw = handler.headers.get("Origin")
    if origin_raw is None:
        return sec_fetch == "same-origin"
    host = _header(handler, "Host").lower()
    if not host:
        return False
    scheme = "https" if _is_https(handler, trust_proxy) else "http"
    default_port = ":443" if scheme == "https" else ":80"
    return origin_raw.strip().lower() == f"{scheme}://{host.removesuffix(default_port)}"


def _safe_next(raw: str) -> str:
    target = (raw or "").strip()
    if (not target or not target.startswith("/") or target.startswith("//")
            or "\\" in target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target)):
        return "/"
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return "/"
    return target


def _cookie_token(handler, trust_proxy: bool) -> str:
    if _has_duplicate_header(handler, "Cookie") or _has_duplicate_header(handler, "X-Forwarded-Proto"):
        return ""
    raw_cookie = handler.headers.get("Cookie")
    if not raw_cookie:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw_cookie)
    except Exception:
        return ""
    name = HTTPS_COOKIE if _is_https(handler, trust_proxy) else HTTP_COOKIE
    morsel = jar.get(name)
    return morsel.value if morsel is not None and morsel.value else ""


def _device_cookie_value(handler, trust_proxy: bool) -> str:
    if _has_duplicate_header(handler, "Cookie") or _has_duplicate_header(handler, "X-Forwarded-Proto"):
        return ""
    jar = SimpleCookie()
    try:
        jar.load(handler.headers.get("Cookie") or "")
    except Exception:
        return ""
    morsel = jar.get(HTTPS_DEVICE_COOKIE if _is_https(handler, trust_proxy) else HTTP_DEVICE_COOKIE)
    return morsel.value if morsel is not None else ""


def _set_cookie_header(raw_token: str, *, secure: bool, max_age: int, device: bool = False) -> str:
    if any(ch <= " " or ch in ";\x7f" for ch in raw_token):
        raise ValueError("invalid cookie value")
    if device:
        name = HTTPS_DEVICE_COOKIE if secure else HTTP_DEVICE_COOKIE
    else:
        name = HTTPS_COOKIE if secure else HTTP_COOKIE
    parts = [f"{name}={raw_token}", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={max_age}"]
    if secure:
        parts.insert(2, "Secure")
    return "; ".join(parts)


def proxy_identity(settings: dict, handler) -> dict | None:
    sent = _header(handler, SECRET_HEADER)
    if not hmac.compare_digest(sent.encode("utf-8"), settings["secret"].encode("utf-8")):
        return None
    uid = _header(handler, settings["user_header"])
    if not uid:
        return None
    email = _header(handler, settings["email_header"])
    return {"id": uid, "name": _header(handler, settings["name_header"]) or email or uid,
            "email": email, "groups": _split(_header(handler, settings["groups_header"]))}


class _HeaderLines:
    def __init__(self, stream):
        self.stream = stream
        self.bare_cr = False

    def readline(self, *args):
        line = self.stream.readline(*args)
        self.bare_cr |= b"\r" in line.removesuffix(b"\n").removesuffix(b"\r")
        return line


class TeamHandler(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    rolling_sessions = False
    settings: dict
    assets: dict
    account_store: AccountStore | None = None
    pair_limiter: RateLimiter | None = None
    login_ip_limiter: RateLimiter | None = None
    token_ip_limiter: RateLimiter | None = None
    sockets: _SocketRegistry | None = None
    timeout = 300
    server_version = "RealMinute"
    sys_version = ""

    def version_string(self) -> str:
        return self.server_version

    def parse_request(self):
        """Refuse a header holding a bare CR: the parser would read the rest of it as another header."""
        stream = self.rfile
        self.rfile = lines = _HeaderLines(stream)
        try:
            parsed = super().parse_request()
        finally:
            self.rfile = stream
        if parsed and lines.bare_cr:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return False
        if parsed:
            for name in ("Content-Length", "Transfer-Encoding"):
                if _has_duplicate_header(self, name):
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return False
            if self.settings.get("mode") == "no-login" and door(self.headers, self._loopback_hosts()) is None:
                self.send_error(HTTPStatus.FORBIDDEN)
                return False
            if self._is_local() and _has_duplicate_header(self, "X-Forwarded-For"):
                self.send_error(HTTPStatus.BAD_REQUEST)
                return False
        return parsed

    def _loopback_hosts(self) -> set[str]:
        """The names this computer answers to, so a name that merely resolves here is refused (DNS rebinding)."""
        address, port = self.connection.getsockname()[:2]
        names = (self.settings["bind_host"], address, "localhost")
        allowed = {f"{name}:{port}".lower() for name in names}
        if port == 80:
            allowed.update(name.lower() for name in names)
        return allowed

    def log_message(self, fmt, *args):
        logging.getLogger(__name__).info("%s %s", self.command, urlparse(getattr(self, "path", "")).path)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         page_csp(self.settings.get("mode", "proxy"), intake_config()["url"]))

    def _write(self, status, body: bytes, content_type: str, *, cache: str = "private, no-store",
               extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._security_headers()
        for name, value in extra_headers or ():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _write_json(self, status, payload, *, extra_headers: list[tuple[str, str]] | None = None) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8", extra_headers=extra_headers)

    def _write_html(self, status, page: str) -> None:
        self._write(status, page.encode("utf-8"), "text/html; charset=utf-8")

    def _redirect(self, location: str, *, extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(int(HTTPStatus.SEE_OTHER))
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self._security_headers()
        for name, value in extra_headers or ():
            self.send_header(name, value)
        self.end_headers()

    def _write_asset(self, asset: Path) -> None:
        self._write(HTTPStatus.OK, asset.read_bytes(), _TYPES[asset.suffix], cache="private, no-cache")

    def _is_local(self) -> bool:
        return self.settings.get("mode") == "local"

    def _local_session(self) -> tuple[dict, dict] | None:
        cached = getattr(self, "_cached_local_session", False)
        if cached is not False:
            return cached
        store = self.account_store
        if store is None:
            self._cached_local_session = None
            return None
        token = _cookie_token(self, self.settings["trust_proxy"])
        result = store.resolve_session(token) if token else None
        self._cached_local_session = result
        return result

    def _current_identity(self) -> dict | None:
        if self._is_local():
            pair = self._local_session()
            return pair[0] if pair is not None else None
        if self.settings.get("mode") == "no-login":
            return {"id": "developer", "name": "developer", "email": ""}
        return proxy_identity(self.settings, self)

    def _signed_in(self) -> dict | None:
        who = self._current_identity()
        page_user = self.headers.get("X-RealMinute-Page-User")
        if who is None or (page_user is not None and unquote(page_user) != who["id"]):
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
            return None
        return who

    def _meet_write_allowed(self) -> bool:
        if self._is_local():
            if not (self.headers.get("X-Requested-With") == "XMLHttpRequest"
                    and _strict_origin_ok(self, self.settings["trust_proxy"])):
                return False
            pair = self._local_session()
            if pair is None:
                return False
            sent = self.headers.get("X-CSRF-Token") or ""
            self._csrf_stale = not hmac.compare_digest(sent.encode("utf-8"), pair[1]["csrf_token"].encode("ascii"))
            return not self._csrf_stale
        return super()._meet_write_allowed()

    def _meet_reject_csrf(self) -> None:
        if not getattr(self, "_csrf_stale", False):
            return super()._meet_reject_csrf()
        self._discard_unread_body()
        self._reject_stale_csrf()

    def _discard_unread_body(self) -> None:
        # Closing a socket with unread request bytes resets it, and the browser loses the response.
        raw = (self.headers.get("Content-Length") or "").strip()
        remaining = min(int(raw), _REFUSED_BODY_MAX_BYTES) if raw.isdigit() else 0
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                return
            remaining -= len(chunk)

    def _reject_stale_csrf(self) -> None:
        self._write_json(HTTPStatus.FORBIDDEN, {
            "ok": False, "error": "회의록 페이지에서 다시 시도하세요.", "block": "csrf-stale"})

    def _meet_live_socket(self, level=None, known=None) -> None:
        if not self._is_local():
            return super()._meet_live_socket(level, known)
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            self._meet_reject_csrf()
            return
        pair = self._local_session()
        if pair is None:
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
            return
        who, sess = pair
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        accept = live.handshake_response(self.headers)
        if accept is None:
            self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "WebSocket 연결 요청이 아닙니다."})
            return
        web._wire_live(backend)
        self.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("ascii"))
        self.close_connection = True
        registry = self.sockets
        uid, sid = who["id"], sess["id"]
        raw_token = _cookie_token(self, self.settings["trust_proxy"])

        def on_open(conn: live.Conn) -> None:
            if registry is not None:
                registry.register(uid, sid, conn)
            if self.account_store is None or self.account_store.resolve_session(raw_token) is None:
                if registry is not None:
                    registry.close_session(uid, sid)

        def on_close(conn: live.Conn) -> None:
            if registry is not None:
                registry.unregister(uid, sid, conn)

        def session_alive() -> bool:
            return self.account_store is not None and self.account_store.resolve_session(raw_token) is not None

        caption_cb = lambda conn, message: self._meet_caption_stream(backend, conn, message)
        if level is None:
            live.HUB.serve(self.rfile, self.wfile, self._meet_identity(), getattr(self, "connection", None),
                           on_open=on_open, on_close=on_close, caption_stream=caption_cb,
                           session_alive=session_alive)
        else:
            live.HUB.serve(self.rfile, self.wfile, self._meet_identity(), getattr(self, "connection", None),
                           level, *self._meet_live_records(backend), known, alone=self._meet_guest(),
                           on_open=on_open, on_close=on_close, caption_stream=caption_cb,
                           session_alive=session_alive, can_record=self._meet_can_record(backend, level))

    def _csrf(self, uid: str) -> str:
        if self._is_local():
            pair = self._local_session()
            return pair[1]["csrf_token"] if pair is not None else ""
        return hmac.new(self.settings["secret"].encode("utf-8"), b"logout:" + uid.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def _page(self, who: dict, extra: dict | None = None) -> str:
        is_admin = "1"
        if self._is_local():
            admin_groups = set(self.settings["admin_groups"])
            is_admin = "1" if not admin_groups.isdisjoint(who.get("groups") or ()) else "0"
        features = ["review", "materials", "practice-run"]
        if not isinstance(web.meeting_photos, _NoPhotos):
            features.append("photo")
        if web.hwpx_available():
            features.append("hwpx")
        if is_admin == "1" or self._is_local():
            features.append("wiki")
        features.extend(web.PRODUCT_FEATURES)
        if web.backup_service() and self._meet_may_back_up():
            features.append("backup")
        data = {"admin": is_admin, "user-email": who["email"] or who["id"], "user-id": who["id"],
                 "logout-csrf": self._csrf(who["id"]), "features": " ".join(features)}
        if self._is_local():
            data["auth-mode"] = "local"
        if self.settings.get("mode") == "no-login":
            data["logout"] = "none"
        if access.GUEST_GROUP in (who.get("groups") or ()):
            data["guest"] = "1"
        if self._meet_developer():
            data["developer"] = "1"
        data.update(extra or {})
        attributes = " ".join(f'data-{key}="{html.escape(value)}"' for key, value in data.items())
        return ('<!doctype html><html lang="ko"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1.0,user-scalable=no">'
                '<title>RealMinute</title><link rel="stylesheet" href="/static/app/meetings-app.css"></head>'
                f'<body><div id="app" {attributes}></div>'
                '<script type="module" src="/static/app/meetings-app.js"></script></body></html>')

    def _read_body_dict(self) -> dict:
        if _has_duplicate_header(self, "Transfer-Encoding") or _has_duplicate_header(self, "Content-Length"):
            raise _BodyError(HTTPStatus.BAD_REQUEST, "중복 요청 헤더는 허용되지 않습니다.")
        te = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if te:
            raise _BodyError(HTTPStatus.BAD_REQUEST, "지원하지 않는 전송 형식입니다.")
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len:
            return {}
        if not raw_len.isdigit():
            raise _BodyError(HTTPStatus.BAD_REQUEST, "요청 본문 길이가 올바르지 않습니다.")
        length = int(raw_len)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        limit = _JSON_MAX_BYTES if ctype == "application/json" else _FORM_MAX_BYTES
        if length == 0:
            return {}
        if length > limit:
            raise _BodyError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "요청 본문이 너무 큽니다.")
        data = self.rfile.read(length)
        if ctype == "application/json":
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise _BodyError(HTTPStatus.BAD_REQUEST, "요청 본문 형식이 올바르지 않습니다.")
            if not isinstance(parsed, dict):
                raise _BodyError(HTTPStatus.BAD_REQUEST, "요청 본문 형식이 올바르지 않습니다.")
            return parsed
        parsed_form = parse_qs(data.decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[0] for k, v in parsed_form.items() if v}

    def _read_body_or_error(self) -> dict | None:
        try:
            return self._read_body_dict()
        except _BodyError as exc:
            self._write_json(exc.status, {"ok": False, "error": exc.message})
            return None

    def _prefers_json(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        accept = (self.headers.get("Accept") or "").lower()
        return ctype == "application/json" or "application/json" in accept

    def _request_ip(self) -> str:
        return _client_ip(self, self.settings["trust_proxy"], self.settings.get("trust_proxy_hops", 1))

    def _device_entries(self) -> list[str]:
        value = _device_cookie_value(self, self.settings["trust_proxy"])
        return [entry for entry in value.split("~") if _DEVICE_ENTRY_RE.fullmatch(entry)][:DEVICE_ACCOUNTS]

    def _device_entry_nonce(self, entry: str, email: str) -> str:
        assert self.account_store is not None
        nonce, _, mark = entry.partition(".")
        expected = self.account_store.password_bound_mac(email, nonce) if nonce else ""
        if expected and hmac.compare_digest(mark.encode("utf-8"), expected.encode("ascii")):
            return nonce
        return ""

    def _known_device_nonce(self, email: str) -> str:
        return next(filter(None, (self._device_entry_nonce(entry, email) for entry in self._device_entries())), "")

    def _device_cookie(self, email: str) -> tuple[str, str]:
        assert self.account_store is not None
        nonce = secrets.token_urlsafe(16)
        others = [entry for entry in self._device_entries() if not self._device_entry_nonce(entry, email)]
        entries = [f"{nonce}.{self.account_store.password_bound_mac(email, nonce)}", *others]
        secure = _is_https(self, self.settings["trust_proxy"])
        return ("Set-Cookie", _set_cookie_header("~".join(entries[:DEVICE_ACCOUNTS]), secure=secure,
                                                 max_age=DEVICE_TTL_SEC, device=True))

    def _check_rate_limit(self, key: str, *, bucket: str = "login",
                          per_address: bool = True) -> tuple[str, str, str] | None:
        ip = self._request_ip()
        assert self.pair_limiter is not None
        ip_lim = self.login_ip_limiter if bucket in ("login", "pwchange") else self.token_ip_limiter
        assert ip_lim is not None
        wait = self.pair_limiter.retry_after_sec(key)
        if per_address:
            wait = max(wait, ip_lim.retry_after_sec(f"{bucket}:{ip}"))
        if wait > 0:
            self._write_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "요청이 너무 많습니다. 잠시 뒤 다시 시도하세요."},
                extra_headers=[("Retry-After", str(wait))],
            )
            return None
        return key, ip, bucket

    def _record_rate_failure(self, key: str, ip: str, bucket: str = "login") -> None:
        assert self.pair_limiter is not None
        ip_lim = self.login_ip_limiter if bucket in ("login", "pwchange") else self.token_ip_limiter
        assert ip_lim is not None
        self.pair_limiter.record_failure_retry_after_sec(key)
        ip_lim.record_failure_retry_after_sec(f"{bucket}:{ip}")

    def _reset_rate_limit(self, key: str) -> None:
        assert self.pair_limiter is not None
        self.pair_limiter.reset(key)

    def _require_local_csrf(self, body: dict | None = None) -> tuple[dict, dict] | None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            self._meet_reject_csrf()
            return None
        pair = self._local_session()
        if pair is None:
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
            return None
        sent = self.headers.get("X-CSRF-Token") or (body.get("csrf") if body else "") or ""
        expected = pair[1]["csrf_token"]
        if not hmac.compare_digest(str(sent).encode("utf-8"), expected.encode("ascii")):
            self._reject_stale_csrf()
            return None
        return pair

    def _groups_per_role(self) -> tuple[tuple[str, list[str]], ...]:
        return (("admin", self.settings["admin_groups"]),
                ("approver", self.settings["approver_groups"] or ["approver"]))

    def _as_groups(self, roles: list) -> list:
        per_role = dict(self._groups_per_role())
        groups = []
        for raw in roles:
            role = str(raw).strip()
            names = per_role.get(role)
            if names and role != "admin":
                names = [name for name in names if name not in per_role["admin"]]
                if not names:
                    raise AccountError("승인자 그룹이 관리자 그룹과 같아 승인자만 따로 초대할 수 없습니다. "
                                       "관리자로 초대하거나 서버의 승인자 그룹을 다르게 설정하세요.")
            groups.append(names[0] if names else raw)
        return groups

    def _as_roles(self, row: dict) -> dict:
        roles = dict(self._groups_per_role())
        held = set(row.get("groups") or ())
        named = [role for role, names in roles.items() if not held.isdisjoint(names)]
        rest = [group for group in row.get("groups") or ()
                if group not in roles and not any(group in names for names in roles.values())]
        return {**row, "groups": named + rest}

    def _require_admin(self, pair: tuple[dict, dict]) -> bool:
        who = pair[0]
        if set(self.settings["admin_groups"]).isdisjoint(who.get("groups") or ()):
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "관리자 권한이 필요합니다."})
            return False
        return True

    def _expire_cookie_headers(self) -> list[tuple[str, str]]:
        secure = _is_https(self, self.settings["trust_proxy"])
        if secure:
            return [
                ("Set-Cookie", _set_cookie_header("", secure=True, max_age=0)),
                ("Set-Cookie", f"{HTTP_COOKIE}=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0"),
            ]
        return [("Set-Cookie", _set_cookie_header("", secure=False, max_age=0))]

    def _reset_way(self) -> dict[str, str]:
        return {"reset": "mail" if self.settings.get("mail") else ""}

    def _write_auth_screen(self, screen: str, next_path: str = "/") -> None:
        way = "".join(f' data-{key}="{html.escape(value)}"' for key, value in self._reset_way().items())
        self._write_html(HTTPStatus.OK, (
            '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1.0,user-scalable=no">'
            '<title>RealMinute</title><link rel="stylesheet" href="/auth/static/meetings-app.css"></head>'
            f'<body><div id="app" data-auth-screen="{screen}" data-next="{html.escape(_safe_next(next_path))}"{way}></div>'
            '<script type="module" src="/auth/static/meetings-app.js"></script></body></html>'))

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            return self._write_json(HTTPStatus.OK, {"ok": True})
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._is_local():
            if parsed.path == "/login":
                return self._write_auth_screen("login", (params.get("next") or ["/"])[0])
            if parsed.path in ("/signup", "/reset"):
                return self._write_auth_screen(parsed.path[1:])
            if parsed.path == "/forgot":
                if not self.settings.get("mail"):
                    return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
                return self._write_auth_screen("forgot")
            if parsed.path == "/setup":
                assert self.account_store is not None
                if not self.settings["allow_web_setup"] or self.account_store.user_count() > 0:
                    return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
                return self._write_auth_screen("setup")
            if parsed.path.startswith("/auth/static/"):
                name = parsed.path.removeprefix("/auth/static/")
                asset = self.assets.get(name) if _is_public_asset(name) else None
                if asset is None:
                    return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
                return self._write_asset(asset)
            if parsed.path in ("/", "/meetings") and self._current_identity() is None:
                accept = (self.headers.get("Accept") or "").lower()
                if "text/html" in accept:
                    target = parsed.path if not parsed.query else f"{parsed.path}?{parsed.query}"
                    return self._redirect(f"/login?next={quote(target, safe='/')}")
            if parsed.path == "/auth/session":
                if self.rolling_sessions:
                    token = _cookie_token(self, self.settings["trust_proxy"])
                    pair = self.account_store.renew_session(token)
                else:
                    pair = self._local_session()
                if pair is None:
                    return self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
                return self._write_json(HTTPStatus.OK, {
                    "ok": True, "user": pair[0]["id"], "csrf": pair[1]["csrf_token"]})
            if parsed.path == "/auth/invites":
                pair = self._local_session()
                if pair is None:
                    return self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
                if not self._require_admin(pair):
                    return None
                assert self.account_store is not None
                invites = [self._as_roles(row) for row in self.account_store.list_invites()]
                return self._write_json(HTTPStatus.OK, {"ok": True, "invites": invites})
            if parsed.path == "/auth/users":
                pair = self._local_session()
                if pair is None:
                    return self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
                if not self._require_admin(pair):
                    return None
                assert self.account_store is not None
                users = [self._as_roles(row) for row in self.account_store.list_users()]
                return self._write_json(HTTPStatus.OK, {"ok": True, "users": users})
        who = self._signed_in()
        if who is None:
            return
        if parsed.path == "/auth/session":
            return self._write_json(HTTPStatus.OK, {"ok": True, "user": who["id"]})
        if backup_service.handle(self, parsed):
            return
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        if parsed.path in ("/", "/meetings"):
            return self._write_html(HTTPStatus.OK, self._page(who))
        asset = self.assets.get(parsed.path.removeprefix("/static/app").lstrip("/"))
        if asset is not None:
            return self._write_asset(asset)
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        if self._is_local():
            if parsed.path == "/auth/login":
                return self._local_login()
            if parsed.path == "/auth/signup":
                return self._local_signup()
            if parsed.path == "/auth/reset":
                return self._local_reset()
            if parsed.path == "/auth/forgot":
                return self._local_forgot()
            if parsed.path == "/auth/setup":
                return self._local_setup()
            if parsed.path == "/auth/password":
                return self._local_password_change()
            if parsed.path == "/auth/logout-all":
                return self._local_logout_all()
            if parsed.path == "/auth/invites":
                return self._local_invite_create()
            if parsed.path.startswith("/auth/users/"):
                return self._local_user_action(parsed.path)
        if parsed.path == "/logout":
            if self._is_local() and self._current_identity() is None:
                if not _strict_origin_ok(self, self.settings["trust_proxy"]):
                    return self._meet_reject_csrf()
                return self._redirect("/login", extra_headers=self._expire_cookie_headers())
            who = self._signed_in()
            if who is None:
                return
            return self._logout(who)
        who = self._signed_in()
        if who is None:
            return
        if backup_service.handle(self, parsed):
            return
        if not self._route_meetings_post(parsed):
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_DELETE(self):  # noqa: N802
        parsed = urlparse(self.path)
        if self._is_local() and parsed.path.startswith("/auth/invites/"):
            return self._local_invite_revoke(parsed.path)
        if self._signed_in() is not None and not self._route_meetings_delete(parsed):
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def _session_ttl(self) -> int:
        return self.account_store.session_ttl_sec

    def _reset_password(self, token: str, password: str) -> str:
        return self.account_store.reset_password_with_token(token, password)

    def _replace_window_session(self) -> None:
        if self.rolling_sessions:
            self._end_session()

    def _end_session(self) -> None:
        token = _cookie_token(self, self.settings["trust_proxy"])
        revoked = self.account_store.revoke_session(token)
        if revoked is not None and self.sockets is not None:
            self.sockets.close_session(*revoked)

    def _local_login(self) -> None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        email = normalize_email(str(body.get("email") or ""))
        password = str(body.get("password") or "")
        next_path = _safe_next(str(body.get("next") or "/"))
        ip = self._request_ip()
        assert self.account_store is not None
        too_long = len(email) > 254
        device = "" if too_long else self._known_device_nonce(email)
        rl_key = f"login-device:{device}" if device else f"login:{ip}:{email}"
        checked = self._check_rate_limit(rl_key, bucket="login", per_address=not device)
        if checked is None:
            return
        try:
            user = None if too_long else self.account_store.authenticate(email, password)
        except ScryptBusyError as exc:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": public_error(exc)},
                                    extra_headers=[("Retry-After", "1")])
        if user is None:
            self._record_rate_failure(*checked)
            return self._write_json(HTTPStatus.UNAUTHORIZED,
                                    {"ok": False, "error": "계정 또는 비밀번호를 확인하세요."})
        self._reset_rate_limit(rl_key)
        ttl = self._session_ttl()
        sess, raw_token = self.account_store.create_session(user, ttl_sec=ttl)
        self._replace_window_session()
        secure = _is_https(self, self.settings["trust_proxy"])
        cookie_age = int(MAX_ROLLING_SESSION_AGE.total_seconds()) if self.rolling_sessions else ttl
        cookies = [
            ("Set-Cookie", _set_cookie_header(raw_token, secure=secure, max_age=cookie_age)),
            self._device_cookie(email),
        ]
        if self._prefers_json():
            return self._write_json(HTTPStatus.OK, {"ok": True, "user": user, "csrf": sess["csrf_token"], "next": next_path},
                                    extra_headers=cookies)
        self._redirect(next_path, extra_headers=cookies)

    def _local_signup(self) -> None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        ip = self._request_ip()
        rl_key = f"signup:{ip}"
        checked = self._check_rate_limit(rl_key, bucket="signup")
        if checked is None:
            return
        assert self.account_store is not None
        try:
            user = self.account_store.signup_with_invite(
                str(body.get("token") or ""),
                str(body.get("email") or ""),
                str(body.get("name") or ""),
                str(body.get("password") or ""),
            )
        except ScryptBusyError as exc:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": public_error(exc)},
                                    extra_headers=[("Retry-After", "1")])
        except (InvalidTokenError, ConflictError) as exc:
            self._record_rate_failure(*checked)
            del exc
            return self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "초대 링크를 사용할 수 없습니다. 운영자에게 새 초대를 요청하세요."},
            )
        except AccountError as exc:
            self._record_rate_failure(*checked)
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._reset_rate_limit(rl_key)
        self._write_json(HTTPStatus.CREATED, {"ok": True, "user": user})

    def _local_reset(self) -> None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        ip = self._request_ip()
        rl_key = f"reset:{ip}"
        checked = self._check_rate_limit(rl_key, bucket="reset")
        if checked is None:
            return
        assert self.account_store is not None
        try:
            uid = self._reset_password(str(body.get("token") or ""), str(body.get("password") or ""))
        except ScryptBusyError as exc:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": public_error(exc)},
                                    extra_headers=[("Retry-After", "1")])
        except (InvalidTokenError, AccountError) as exc:
            self._record_rate_failure(*checked)
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._reset_rate_limit(rl_key)
        if self.sockets is not None:
            self.sockets.close_user(uid)
        cookies = [*self._expire_cookie_headers(), self._device_cookie(self.account_store.email_of(uid))]
        self._write_json(HTTPStatus.OK, {"ok": True}, extra_headers=cookies)

    def _local_forgot(self) -> None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        mail = self.settings.get("mail")
        if not mail:
            return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
        checked = self._check_rate_limit(f"forgot:{self._request_ip()}", bucket="forgot")
        if checked is None:
            return
        self._record_rate_failure(*checked)
        threading.Thread(target=_mail_reset_link, daemon=True, args=(
            self.account_store, mail, self.settings["recordings_dir"], str(body.get("email") or ""))).start()
        self._write_json(HTTPStatus.OK, {"ok": True})

    def _local_setup(self) -> None:
        assert self.account_store is not None
        if not self.settings["allow_web_setup"] or self.account_store.user_count() > 0:
            return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        ip = self._request_ip()
        rl_key = f"setup:{ip}"
        checked = self._check_rate_limit(rl_key, bucket="setup")
        if checked is None:
            return
        try:
            user = self.account_store.consume_setup_token(
                str(body.get("token") or ""),
                str(body.get("email") or ""),
                str(body.get("name") or ""),
                str(body.get("password") or ""),
            )
        except ScryptBusyError as exc:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": public_error(exc)},
                                    extra_headers=[("Retry-After", "1")])
        except ConflictError as exc:
            return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": public_error(exc)})
        except (InvalidTokenError, AccountError) as exc:
            self._record_rate_failure(*checked)
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._reset_rate_limit(rl_key)
        (self.account_store.auth_dir / _SETUP_LINK).unlink(missing_ok=True)
        self._write_json(HTTPStatus.CREATED, {"ok": True, "user": user})

    def _local_password_change(self) -> None:
        body = self._read_body_or_error()
        if body is None:
            return
        pair = self._require_local_csrf(body)
        if pair is None:
            return
        who = pair[0]
        assert self.account_store is not None
        rl_key = f"pwchange:{who['id']}"
        checked = self._check_rate_limit(rl_key, bucket="pwchange")
        if checked is None:
            return
        try:
            self.account_store.change_password(
                who["id"],
                str(body.get("current_password") or ""),
                str(body.get("new_password") or ""),
            )
        except ScryptBusyError as exc:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": public_error(exc)},
                                    extra_headers=[("Retry-After", "1")])
        except InvalidCredentialsError as exc:
            self._record_rate_failure(*checked)
            return self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": public_error(exc)})
        except AccountError as exc:
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._reset_rate_limit(rl_key)
        if self.sockets is not None:
            self.sockets.close_user(who["id"])
        cookies = [*self._expire_cookie_headers(), self._device_cookie(who["email"])]
        self._write_json(HTTPStatus.OK, {"ok": True}, extra_headers=cookies)

    def _local_logout_all(self) -> None:
        body = self._read_body_or_error()
        if body is None:
            return
        pair = self._require_local_csrf(body)
        if pair is None:
            return
        who = pair[0]
        assert self.account_store is not None
        self.account_store.revoke_all_sessions(who["id"])
        if self.sockets is not None:
            self.sockets.close_user(who["id"])
        self._write_json(HTTPStatus.OK, {"ok": True}, extra_headers=self._expire_cookie_headers())

    def _local_invite_create(self) -> None:
        body = self._read_body_or_error()
        if body is None:
            return
        pair = self._require_local_csrf(body)
        if pair is None or not self._require_admin(pair):
            return
        ttl_raw = body.get("ttl_sec", DEFAULT_INVITE_TTL_SEC)
        if not fields.is_whole_number(ttl_raw, 1):
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "유효기간 값이 올바르지 않습니다."})
        groups = body.get("groups")
        if isinstance(groups, str):
            groups = _split(groups)
        elif not isinstance(groups, list):
            groups = None
        assert self.account_store is not None
        try:
            if groups is not None:
                groups = self._as_groups(groups)
            record, raw_token = self.account_store.create_invite(
                pair[0]["id"],
                email_hint=str(body.get("email") or ""),
                name_hint=str(body.get("name") or ""),
                groups=groups,
                ttl_sec=ttl_raw,
            )
        except AccountError as exc:
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._write_json(HTTPStatus.CREATED, {"ok": True, "invite": self._as_roles(record), "link": f"/signup#token={raw_token}"})

    def _local_invite_revoke(self, path: str) -> None:
        pair = self._require_local_csrf()
        if pair is None or not self._require_admin(pair):
            return
        invite_id = unquote(path.removeprefix("/auth/invites/").strip("/"))
        assert self.account_store is not None
        changed = self.account_store.revoke_invite(pair[0]["id"], invite_id)
        if not changed:
            return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
        self._write_json(HTTPStatus.OK, {"ok": True})

    def _delete_user_credentials(self, user_id: str) -> None:
        pass

    def _end_account_access(self, uid: str) -> None:
        try:
            reference_consent.revoke_account_tickets(self.settings["recordings_dir"], uid)
        finally:
            if self.sockets is not None:
                self.sockets.close_user(uid)

    def _local_user_action(self, path: str) -> None:
        body = self._read_body_or_error()
        if body is None:
            return
        pair = self._require_local_csrf(body)
        if pair is None or not self._require_admin(pair):
            return
        rest = path.removeprefix("/auth/users/").split("/")
        if len(rest) != 2 or not rest[0]:
            return self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})
        target_id, action = unquote(rest[0]), rest[1]
        assert self.account_store is not None
        try:
            if action == "suspend":
                user = self.account_store.suspend_user(pair[0]["id"], target_id)
                self._end_account_access(target_id)
                return self._write_json(HTTPStatus.OK, {"ok": True, "user": self._as_roles(user)})
            if action == "reactivate":
                user = self.account_store.reactivate_user(pair[0]["id"], target_id)
                return self._write_json(HTTPStatus.OK, {"ok": True, "user": self._as_roles(user)})
            if action == "delete":
                user = self.account_store.delete_user(pair[0]["id"], target_id)
                result = {"ok": True, "user": self._as_roles(user)}
                try:
                    self._end_account_access(target_id)
                finally:
                    try:
                        self._delete_user_credentials(target_id)
                    except OSError:
                        result["warning"] = "계정은 삭제되었으나 API 키 저장소를 정리하지 못했습니다."
                return self._write_json(HTTPStatus.OK, result)
        except OSError:
            return self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                                    {"ok": False, "error": "계정과 기기 상태를 확인하세요. 변경을 모두 저장하지 못했습니다."})
        except ConflictError as exc:
            return self._write_json(HTTPStatus.CONFLICT, {"ok": False, "error": public_error(exc)})
        except AccountError as exc:
            return self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": public_error(exc)})
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def _logout(self, who: dict) -> None:
        if self._is_local():
            body = self._read_body_or_error()
            if body is None:
                return
            pair = self._require_local_csrf(body)
            if pair is None:
                return
            assert self.account_store is not None
            self._end_session()
            return self._redirect("/login", extra_headers=self._expire_cookie_headers())

        length = self.headers.get("Content-Length", "")
        body = self.rfile.read(int(length)) if length.isdigit() and int(length) <= 4096 else b""
        token = (parse_qs(body.decode("latin-1")).get("csrf") or [""])[0]
        if not (browser_origin_allowed(self) and hmac.compare_digest(token.encode("utf-8"),
                                                                     self._csrf(who["id"]).encode("ascii"))):
            return self._meet_reject_csrf()
        self._redirect(self.settings["logout_url"])


class _Server(ThreadingHTTPServer):
    request_queue_size = 64
    account_store: AccountStore
    sockets: _SocketRegistry


def _make_store(settings: dict) -> AccountStore:
    rec_root = settings["recordings_dir"]
    admin_group = settings["admin_groups"][0] if settings["admin_groups"] else "admin"
    approver_group = settings["approver_groups"][0] if settings["approver_groups"] else ""
    audit_fn = functools.partial(access.audit, rec_root)
    return AccountStore(
        settings["auth_dir"],
        admin_group=admin_group,
        approver_group=approver_group,
        audit_fn=audit_fn,
    )


def _is_loopback(host: str) -> bool:
    return ipaddress.ip_address(socket.gethostbyname(host)).is_loopback


def configure_local_sign_in(settings: dict, assets: dict, store: AccountStore, base: type) -> type:
    def local_identity(handler):
        if getattr(handler, "phone_user", None):
            return handler.phone_user
        token = _cookie_token(handler, settings["trust_proxy"])
        pair = store.resolve_session(token) if token else None
        return pair[0] if pair is not None else None

    def inactive_accounts():
        return [user["id"] for user in store.list_users()
                if user["status"] != "active" and access.GUEST_GROUP not in user["groups"]]

    def active_accounts():
        return [{"id": user["id"], "name": user["name"]} for user in store.list_users()
                if user["status"] == "active" and access.GUEST_GROUP not in user["groups"]]

    web.configure(identity=local_identity, photos=_NoPhotos())
    web.configure_access(enabled=True, admin_groups=settings["admin_groups"], accounts=active_accounts,
                         approver_groups=settings["approver_groups"], inactive=inactive_accounts,
                         names=lambda: {user["id"]: user["name"] for user in store.list_users()},
                         people=store.list_users)
    return type("ConfiguredLocalTeamHandler", (base,), {
        "settings": settings,
        "assets": assets,
        "account_store": store,
        "pair_limiter": RateLimiter(window_sec=900.0, max_failures=5, backoffs=(5, 30, 300)),
        "login_ip_limiter": RateLimiter(window_sec=60.0, max_failures=300, backoffs=(15,)),
        "token_ip_limiter": RateLimiter(window_sec=60.0, max_failures=60, backoffs=(30,)),
        "sockets": _SocketRegistry(),
    })


def build_server(settings: dict, host: str, port: int, *, account_store: AccountStore | None = None) -> _Server:
    assets = {path.name: path for path in settings["web_dir"].iterdir() if path.is_file() and path.suffix in _TYPES}
    web.configure_developer(enabled=settings.get("developer", False))
    web.configure(markdown_render=markdown_html, security=markdown_html)
    if settings.get("mode") == "no-login":
        if not _is_loopback(host):
            raise ValueError("--no-login serves only a loopback address such as 127.0.0.1")
        settings = {**settings, "bind_host": host}
        handler = type("ConfiguredNoLoginHandler", (TeamHandler,), {"settings": settings, "assets": assets})
        web.configure(identity=handler._current_identity, photos=_NoPhotos())
        web.configure_access(enabled=False)
        return _Server((host, port), handler)
    if settings.get("mode", "proxy") == "local":
        if not settings.get("allow_plain_http") and not _is_loopback(host):
            raise ValueError(
                f"local sign-in would take passwords over plain HTTP on {host or 'every interface'!r}; "
                "bind 127.0.0.1 behind a TLS reverse proxy, or set REALMINUTE_ALLOW_PLAIN_HTTP=1 "
                "if only that proxy can reach this port"
            )
        store = account_store if account_store is not None else _make_store(settings)
        handler = configure_local_sign_in(settings, assets, store, TeamHandler)
        handler.rolling_sessions = True
        server = _Server((host, port), handler)
        server.account_store = store
        server.sockets = handler.sockets
        return server

    web.configure(identity=lambda handler: proxy_identity(settings, handler), photos=_NoPhotos())
    web.configure_access(enabled=True, admin_groups=settings["admin_groups"],
                         approver_groups=settings["approver_groups"])
    handler = type("ConfiguredTeamHandler", (TeamHandler,), {"settings": settings, "assets": assets})
    return _Server((host, port), handler)


def _prompt(label: str, *, secret: bool = False) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(label) if secret else input(label)
    print(label, end="", flush=True)
    return sys.stdin.readline().rstrip("\r\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m realminute.teamserver", description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1", help="address the server binds to (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--init-admin", action="store_true", help="create the first local admin account")
    parser.add_argument("--reset-password", metavar="EMAIL_OR_ID", help="reset a local account password")
    parser.add_argument("--no-login", action="store_true",
                        help="developer tool: serve --data on this computer without accounts (REALMINUTE_DEVELOPER=1)")
    parser.add_argument("--data", help="recordings folder for --no-login")
    args = parser.parse_args(argv)
    if args.data is not None and not args.data.strip():
        parser.error("--data names no folder")
    if args.no_login != bool(args.data) or (args.no_login and (args.init_admin or args.reset_password)):
        parser.error("--no-login needs --data <folder> and no account option; --data works only with --no-login")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if os.name != "nt":
        os.umask(0o077)
    try:
        data = None if args.data is None else Path(args.data).resolve()
        settings = settings_from(os.environ, no_login_data=data)
        if args.init_admin or args.reset_password:
            if settings.get("mode") != "local":
                raise ValueError("--init-admin and --reset-password require REALMINUTE_AUTH_MODE=local")
            store = _make_store(settings)
            try:
                if args.init_admin:
                    email = _prompt("Admin email: ")
                    name = _prompt("Admin name: ")
                    password = _prompt("Password (12+ chars): ", secret=True)
                    user = store.bootstrap_admin(email, name, password)
                    print(f"Created admin account: {user['id']} ({user['email']})")
                else:
                    password = _prompt("New password (12+ chars): ", secret=True)
                    uid = store.reset_password_cli(args.reset_password, password)
                    print(f"Reset password for account: {uid}")
            finally:
                store.close()
            return 0
        server = build_server(settings, args.host, args.port)
        if data:
            data.mkdir(parents=True, exist_ok=True)
            set_host_paths(recordings_root=lambda: data)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"realminute.teamserver: {exc}", file=sys.stderr)
        return 2
    if settings.get("mode") == "local" and settings["allow_web_setup"]:
        store = server.account_store
        if store.user_count() == 0:
            _, setup_token = store.issue_setup_token()
            link = store.auth_dir / _SETUP_LINK
            atomic_write_text(link, f"/setup#token={setup_token}\n", refuse_symlink=True)
            print(f"One-time setup link written to {link} (valid for 1 hour)", flush=True)
    web._meetings_backend()
    backups = backup_service.for_team_server(web._meetings_backend)
    web.configure_backup(backups)
    if backups is not None:
        backups.start()
    search_index = None
    recordings = Path(settings["recordings_dir"]).resolve() if "recordings_dir" in settings else None
    if recordings is not None and recordings.name == "recordings":
        search_index = source_index.start(
            recordings.parent, web._meetings_backend, server_exe=source_index.find_llama(),
            per_person=lambda: settings.get("mode") != "no-login")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    print(f"RealMinute team server on http://{args.host}:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if search_index is not None:
            search_index.close()
        if backups is not None:
            backups.close()
        server.server_close()
        if settings.get("mode") == "local":
            server.account_store.close()
        web._MEET_BACKEND.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
