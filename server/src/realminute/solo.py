from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import hmac
import html
from http.cookies import SimpleCookie
import json
import os
import re
import secrets
import select
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from realminute import (access, backup_service, desktop_ai, desktop_cli, desktop_database, markdown_html, media_process, onboarding,
                        secret_store, solo_accounts, solo_setup, solo_wiki, source_index, web)
from realminute.personal_devices import AccountError, WEB_COOKIE
from realminute.recording import SessionDamagedError, backups, defer_live_updates
from realminute.solo_phone import MOBILE_REPLY_KEYS, mobile_dispatch
from realminute.teamserver import PAGE_CSP, _TYPES, TeamHandler, _NoPhotos, _SocketRegistry, configure_local_sign_in

SESSION_SEC = 43200
CSP = f"{PAGE_CSP}; form-action 'self'"
LOGIN = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1.0,user-scalable=no">
<title>RealMinute 로그인</title><style>body{font:17px system-ui;background:#f5f6f8;color:#162331}
main{margin:12vh auto;max-width:22rem;padding:2rem;background:white;border-radius:16px}
input,button{font:inherit;padding:.7rem;width:100%;box-sizing:border-box;margin:.4rem 0 1rem}
button{background:#124b45;color:white;border:0;border-radius:8px}</style>
<main><h1>RealMinute</h1><p>이 컴퓨터에 저장된 회의를 엽니다.</p>
<form method="post" action="/login"><label>계정<input name="user" autocomplete="username" required></label>
<label>비밀번호<input name="password" type="password" autocomplete="current-password" required></label>
<button>로그인</button></form></main></html>"""
_ALONE_POST_ROUTES = frozenset((
    "start", "chunk", "stop", "pause", "stop-stalled", "finalize-received", "upload",
    "memo", "transcribe", "trim", "trim/suggest", "attachment", "cancel", "minutes/edit", "minutes/preview",
    "minutes/share-brief", "minutes/restore-shared", "info/undo", "discard", "delete", "restore", "hwpx/render",
    "recovery/analyze", "recovery/apply", "transcript/highlight",
    "revise", "answer", "questions/dismiss", "review/resume", "minutes/confirm", "wiki/request", "wiki/approve",
    "wiki/resume", "wiki/withdraw", "authoring-choices", "reference-consent"))


class Sessions:
    def __init__(self, on_revoke):
        self._on_revoke = on_revoke
        self._lock = threading.Lock()
        self._sessions = {}
        self._streams = {}

    def start(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = (secrets.token_urlsafe(24), time.monotonic() + SESSION_SEC)
        timer = threading.Timer(SESSION_SEC, self.revoke, args=(token,))
        timer.daemon = True
        timer.start()
        return token

    def csrf_holding(self, token, live_socket=None) -> str:
        with self._lock:
            csrf, expiry = self._sessions.get(token, ("", 0))
            if expiry <= time.monotonic():
                return ""
            if live_socket is not None:
                self._streams.setdefault(token, set()).add(live_socket)
            return csrf

    def release(self, token, live_socket) -> None:
        with self._lock:
            self._streams.get(token, set()).discard(live_socket)

    def revoke(self, token) -> None:
        with self._lock:
            self._sessions.pop(token, None)
            for conn in self._streams.pop(token, set()):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self._on_revoke(token)


def secret_matches(app, secret) -> bool:
    with app.login_lock:
        return hmac.compare_digest(app.digest(secret, app.account["salt"]), app.account["hash"])


class SoloHandler(solo_accounts.AccessApiMixin, solo_setup.SetupApiMixin, TeamHandler):
    settings = {"mode": "solo"}
    timeout = None
    mobile_reply = False
    app: SimpleNamespace

    def log_message(self, *args):
        pass

    def _current_identity(self):
        return {"id": self.app.user, "name": self.app.user}

    def _security_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)

    def _write_json(self, status, payload, **kwargs):
        if self.mobile_reply:
            payload = {key: payload[key] for key in MOBILE_REPLY_KEYS if key in payload}
        self._meet_write_bytes(status, "application/json", json.dumps(payload).encode(), **kwargs)

    def _write_html(self, status, body):
        self._meet_write_bytes(status, "text/html; charset=utf-8", body.encode())

    def origin_allowed(self, expected_host, expected_origin):
        return (self.headers.get_all("Host") == [expected_host]
                and not self.headers.get("X-Forwarded-Proto")
                and self.headers.get("Origin", expected_origin) == expected_origin
                and self.headers.get("Sec-Fetch-Site") not in ("same-site", "cross-site"))

    def send_asset(self, path) -> bool:
        asset = self.app.assets.get(path.removeprefix("/"))
        if asset:
            self._meet_write_bytes(200, _TYPES[asset.suffix], asset.read_bytes())
        return bool(asset)

    def redirect(self, token):
        cookie = f"{self.app.cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict"
        if not token:
            cookie += "; Max-Age=0"
        self._meet_write_bytes(303, "text/plain", b"", {"Location": "/", "Set-Cookie": cookie})

    def _meet_may_set_choices(self) -> bool:
        return True

    def secret_matches(self, secret) -> bool:
        return secret_matches(self.app, secret)

    def app_page(self, csrf, *, pc_window=True):
        app = self.app
        phone_link = ' data-phone-link="1"' if pc_window and app.devices and app.devices.listener else ""
        first_run = ' data-onboarding="1"' if pc_window and app.desktop else ""
        developer = ' data-developer="1"' if pc_window and getattr(app.args, "developer", False) else ""
        product = "RealMinute · AI 작성" if solo_setup.authoring_ai(app)[1] else "RealMinute · AI 작성 꺼짐"
        features = " ".join([*solo_accounts.page_features(app.args.data), *web.PRODUCT_FEATURES,
                             *(["backup"] if pc_window and web.backup_service() else []),
                             *(["hwpx"] if web.hwpx_available() else [])])
        return self._write_html(200, f"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RealMinute</title>
<link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="{features}"
data-user-email="{html.escape(app.user)}" data-logout-csrf="{csrf}" data-product="{product}"{phone_link}{first_run}{developer}></div>
<script type="module" src="/meetings-app.js"></script></html>""")

    def _dispatch(self):
        app = self.app
        parsed = urlparse(self.path)
        path = parsed.path
        if not self.origin_allowed(app.host, app.origin):
            return self._err(403, "이 컴퓨터에서 회의 화면을 다시 여세요.")
        if app.sign_in_pending:
            return self._err(503, "로그인을 켰습니다. 앱을 다시 시작하세요.")
        if app.desktop and (path == "/mobile" or path.startswith("/mobile/")):
            return self._err(404, "휴대폰 연결 주소를 확인하세요.")
        if app.desktop and self.command == "GET" and path == "/launch" and self.headers.get("X-App-Start"):
            if not self.secret_matches(self.headers["X-App-Start"]):
                return self._err(403, "앱을 다시 시작하세요.")
            return self.redirect(app.sessions.start())
        if self.command == "POST" and path in ("/login", "/logout"):
            size = self.headers.get("Content-Length", "")
            if (self.headers.get("Origin") != app.origin or not re.fullmatch("[0-9]{1,4}", size)
                    or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                return self._err(403, "로그인 화면을 다시 여세요.")
            form = parse_qs(self.rfile.read(int(size)).decode(errors="replace"))
            if path == "/login":
                if not self.secret_matches(form.get("password", [""])[0]) or form.get("user") != [app.user]:
                    return self._write_html(401, LOGIN.replace("<form", "<p>계정과 비밀번호를 확인하세요.</p><form"))
                return self.redirect(app.sessions.start())
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        token = cookie[app.cookie_name].value if app.cookie_name in cookie else ""
        csrf = app.sessions.csrf_holding(token, self.connection if path == "/api/meetings/ws" else None)
        if not csrf:
            if self.command == "GET" and path in ("/", "/meetings", "/login"):
                if app.desktop:
                    return self._write_html(200, '<meta charset="utf-8"><p>로그아웃했습니다. 창을 닫고 앱을 다시 시작하세요.</p>')
                return self._write_html(200, LOGIN)
            return self._err(401, "로그인하세요.")
        self.device_token = token
        if backup_service.handle(self, parsed):
            return
        if app.devices and path == "/api/personal-devices":
            return app.devices.manage(self)
        if app.desktop:
            if path == "/api/access":
                return self.access_api(csrf)
            if path == "/api/onboarding":
                return self.onboarding_api(csrf)
            if path == "/api/authoring":
                return self.authoring_api(csrf)
            if path == "/api/wiki-folder":
                return self.wiki_folder_api(csrf)
            if path == "/api/source-folder":
                return self.source_folder_api(csrf)
            if path == "/api/ai-keys":
                return self.ai_keys_api(csrf)
            if path == "/api/database":
                return self.database_api(csrf)
            if path == "/api/database/test":
                return self.database_api(csrf, testing=True)
            if path == "/api/ai-tools":
                if self.command != "GET":
                    return self._err(405, "지원하지 않는 요청 방식입니다.")
                tools = desktop_cli.describe(app.tool_env, shared_pc=app.shared_pc)
                return self._write_json(200, {"ok": True, "tools": tools})
        if self.command == "POST":
            if path == "/logout":
                if form.get("csrf") != [csrf]:
                    return self._err(403, "화면을 새로 열고 다시 시도하세요.")
                app.sessions.revoke(token)
                return self.redirect("")
            if path.removeprefix("/api/meetings/") not in _ALONE_POST_ROUTES:
                return self._err(403, "이 설치에서는 사용할 수 없습니다.")
            if self._route_meetings_post(parsed):
                return
        elif self.command == "DELETE" and path == "/api/meetings/attachment":
            if self._route_meetings_delete(parsed):
                return
        elif self.command == "GET":
            if path in ("/", "/meetings", "/login"):
                return self.app_page(csrf)
            if self.send_asset(path):
                return
            try:
                if self._route_meetings_get(path, parse_qs(parsed.query, keep_blank_values=True), parsed):
                    return
            finally:
                if path == "/api/meetings/ws":
                    app.sessions.release(token, self.connection)
        self._err(404, "경로를 찾을 수 없습니다.")

    do_GET = do_POST = do_DELETE = do_PATCH = _dispatch


class _WatchedBody:
    def __init__(self, stream, refusal):
        self._stream, self._refusal, self.refused = stream, refusal, None

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def _checked(self, data):
        self.refused = self.refused or self._refusal()
        if self.refused:
            raise ConnectionAbortedError("web access ended")
        return data

    def read(self, size=-1):
        return self._checked(self._stream.read(size))

    def read1(self, size=-1):
        return self._checked(self._stream.read1(size))


class PhoneHandler(SoloHandler):
    timeout = 60
    web_device = ""
    web_generation = ""
    phone_user = approval = None

    def app_page(self, csrf, *, pc_window=False):
        if not self.phone_user:
            return super().app_page(csrf, pc_window=False)
        who = self.phone_user
        return self._write_html(200, self._page({**who, "email": ""}, {
            "admin": "0", "auth-mode": "local",
            "features": " ".join([*solo_accounts.page_features(self.app.args.data), *web.PRODUCT_FEATURES]),
        }))

    def send_asset(self, path):
        if self.app.devices.accounts:
            path = path.removeprefix("/static/app/")
        return super().send_asset(path)

    def _csrf(self, uid):
        return self.web_csrf

    def _web_cut_off(self):
        if self.app.sign_in_pending:
            return 503, "로그인을 켰습니다. 앱을 다시 시작하세요."
        approved = self.approval
        if refused := self.app.devices.web_refusal(self.web_device, self.web_generation, self):
            return refused
        if self.approval != approved and not (
                approved and self.approval and self.approval._replace(inputs=approved.inputs) == approved
                and set(approved.inputs).issubset(self.approval.inputs)):
            return 401, "휴대폰에서 다시 연결하세요."
        return None

    @contextmanager
    def watching_body(self):
        stream = self.rfile
        self.rfile = _WatchedBody(stream, self._web_cut_off)
        try:
            yield
        finally:
            self.rfile = stream

    def _write_json(self, status, payload, **kwargs):
        refused = getattr(self.rfile, "refused", None)
        if refused:
            status, payload = refused[0], {"ok": False, "error": refused[1]}
        super()._write_json(status, payload, **kwargs)

    def _meet_receive_chunk(self, backend, session, qs: dict, seq: int, data: bytes) -> None:
        write, replies = self._write_json, []
        self._write_json = lambda status, payload: replies.append((status, payload))
        try:
            with defer_live_updates(), self.app.devices.lock, session._lock, session.finish_meeting()._lock:
                if refused := self._web_cut_off():
                    self._err(*refused)
                else:
                    current = self._meet_session(backend, session.session_id)
                    if current is session:
                        super()._meet_receive_chunk(backend, session, qs, seq, data)
                    elif current is not None:
                        self._err(404, "녹음 세션을 찾을 수 없습니다.")
        finally:
            self._write_json = write
        (status, payload), = replies
        write(status, payload, chunk_receipt=status == 200 and payload.get("ok") is True)

    def _meet_write_bytes(self, status, content_type, body, headers=None, *, chunk_receipt=False):
        if self.web_device and not chunk_receipt and 200 <= status < 300 and (refusal := self._reply_refusal()):
            return self._err(*refusal)
        super()._meet_write_bytes(status, content_type, body, headers)

    def _reply_refusal(self):
        if refused := self._web_cut_off():
            return refused
        for session in self.read_targets.values():
            if (self._meet_blocked_by_pc_policy(session)
                    or super()._meet_judged(self.app.backend, session).level < access.VIEW):
                return 404, "녹음 세션을 찾을 수 없습니다."
        if self.audio_target and not self._meet_may_listen(self.app.backend, self.audio_target):
            return 403, "이 녹음을 들을 권한이 없습니다."
        return None

    def _meet_continue_download(self):
        return self._reply_refusal() is None

    def _meet_identity(self):
        if self.phone_user:
            return self.phone_user
        who = super()._meet_identity()
        return {**who, "kept_here": self.app.devices.private} if self.web_device else who

    def _meet_blocked_by_pc_policy(self, session):
        if super()._meet_blocked_by_pc_policy(session):
            return True
        if not self.approval:
            return False
        sid = web._judged_meeting(session).session_id
        if self._meet_guest():
            return sid not in self.approval.inputs
        return not self.approval.limit(sid)[0]

    def _limited(self, sid, judged):
        if self.approval and self.approval.limit(sid)[0] < judged.level:
            return web.Judged(self.approval.limit(sid)[0], False)
        return judged

    def _meet_judged(self, backend, session, grants=None):
        judged = super()._meet_judged(backend, session, grants)
        if not self.approval:
            return judged
        limited = self._limited(web._judged_meeting(session).session_id, judged)
        if self.command == "GET" and limited.level >= access.VIEW:
            self.read_targets[session.session_id] = session
        return limited

    def _meet_row_judged(self, backend, row, projects, inactive):
        return self._limited(row.get("backup_of") or row.get("session_id"),
                             super()._meet_row_judged(backend, row, projects, inactive))

    def _meet_may_listen(self, backend, session):
        if self.approval:
            self.audio_target = session
            if not self.approval.limit(web._judged_meeting(session).session_id)[1]:
                return False
        return super()._meet_may_listen(backend, session)

    def _meet_create_input(self, backend, **params):
        if not self.approval:
            return super()._meet_create_input(backend, **params)
        devices = self.app.devices
        device_id = self.web_device or self.headers["X-Device-Id"]

        def register(sid):
            self.approval = devices.remember_input(device_id, self.approval, sid)

        with defer_live_updates() if self.web_device else nullcontext(), devices.lock:
            if self.web_device and (refused := self._web_cut_off()):
                raise AccountError(*refused)
            if params["owner"] != self.approval.target:
                raise AccountError(401, "휴대폰에서 다시 연결하세요.")
            return super()._meet_create_input(backend, register_input=register, **params)

    def _meet_device_principal(self):
        principal = super()._meet_device_principal()
        if self.approval and self.web_device:
            return hashlib.sha256(f"{principal}:{self.web_device}".encode()).hexdigest()
        return principal

    def _meet_upload_key_valid(self, value):
        key = super()._meet_upload_key_valid(value)
        if key and self.approval and self.web_device:
            return hashlib.sha256(f"{self._meet_device_principal()}:{key}".encode()).hexdigest()
        return key

    def _meet_live_socket(self, level=None, known=None):
        if self.phone_user and self.headers.get_all("Origin") != ["https://" + self.server.phone_host]:
            return self._meet_reject_csrf()
        super()._meet_live_socket()

    def _meet_live_scope(self):
        app, device_id, devices = self.app, self.web_device, self.app.devices
        generation = getattr(self, "web_generation", None)
        uid = self.phone_user["id"] if devices.accounts else device_id
        guest = bool(devices.accounts and self._meet_guest())

        def alive():
            if devices.accounts:
                return not self._web_cut_off() and guest == self._meet_guest()
            return not app.sign_in_pending and devices.web_refusal(device_id, generation) is None

        def level(sid):
            if not alive() or guest:
                return access.NONE
            if devices.accounts:
                limit = self.approval.limit(sid)[0]
                if not limit:
                    return access.NONE
                manager = app.backend.session_manager
                try:
                    current = self._meet_live_level(self.phone_user, manager.get_session_for_write,
                                                    manager.list_trash, manager.base_dir, sid)
                except SessionDamagedError:
                    return access.NONE
                return min(current, limit)
            try:
                spare = backups.find(app.backend, sid)
            except SessionDamagedError:
                return access.NONE
            hidden = devices.private & {sid, getattr(spare, "backup_of", None)}
            return access.NONE if hidden else access.MANAGE

        def opened(conn):
            conn.session_alive = alive
            devices.sockets.register(uid, generation, conn)
            if not alive():
                conn.shutdown()

        scope = {"level": level, "known": lambda sid: True, "session_alive": alive, "alone": guest,
                 "on_open": opened, "on_close": lambda conn: devices.sockets.unregister(uid, generation, conn),
                 "caption_stream": lambda conn, message: None}
        if devices.accounts:
            scope["authored"], scope["refused"] = self._meet_live_records(app.backend)
            scope["can_record"] = lambda sid: level(sid) >= access.EDIT
        return scope

    def redirect_signed_out(self):
        self._meet_write_bytes(303, "text/plain", b"", {
            "Location": "/", "Set-Cookie": f"{WEB_COOKIE}=; Path=/; Secure; SameSite=Strict; Max-Age=0"})

    def _meet_may_set_choices(self) -> bool:
        return False

    def _meet_path_refusal(self) -> str:
        return "휴대폰에서는 PC의 파일 경로를 자료로 넣을 수 없습니다."

    def _phone(self):
        self.mobile_reply, self.web_device = False, ""
        self.phone_user = self.approval = None
        self.read_targets, self.audio_target = {}, None
        host = self.server.phone_host
        if not self.origin_allowed(host, "https://" + host):
            return self._err(403, "PC에서 안내한 서버 주소를 다시 여세요.")
        return mobile_dispatch(self, urlparse(self.path))

    def _no_patch(self):
        return self._err(405, "지원하지 않는 요청 방식입니다.")

    do_GET = do_POST = do_DELETE = _phone
    do_PATCH = _no_patch


def _watch_stdin(stdin, stop: threading.Event, on_close) -> None:
    fileno = getattr(stdin, "fileno", None)
    if fileno is None:
        stdin.buffer.read(1)
    elif os.name == "nt":
        import _winapi
        import msvcrt

        handle = msvcrt.get_osfhandle(fileno())
        while not stop.is_set():
            try:
                if _winapi.PeekNamedPipe(handle)[0]:
                    break
            except BrokenPipeError:
                break
            stop.wait(0.2)
    else:
        fd = fileno()
        # Raw reads avoid sys.stdin's buffered lock, which cannot be acquired during
        # interpreter finalization while a daemon thread is blocked in a read.
        while not stop.is_set():
            if select.select([fd], [], [], 0.2)[0]:
                os.read(fd, 1)
                break
    if not stop.is_set():
        on_close()


def serve(args, account, desktop=False, *, device_endpoint=None, server_class, digest, root):
    from realminute.solo_server import SoloServer
    from realminute.personal_devices import PersonalDevices, read_pc_only

    if desktop:
        from realminute import job
        args.data = args.data.resolve()
        job.local_index_root = args.data / "recordings"
    inherited_org = os.environ.get("MINUTES_HOST_ORG", "")
    if desktop:
        try:
            saved_org = onboarding.load_onboarding(args.data)["org_name"]
            if saved_org:
                onboarding.sync_host_org_env(saved_org)
        except onboarding.OnboardingCorruptError:
            print("첫 설정 파일을 읽지 못해 기존 파일을 그대로 두고 시작합니다.", file=sys.stderr, flush=True)
    tempfile.tempdir = str(args.data)
    settings = solo_accounts.settings_for(args.data, developer=getattr(args, "developer", False))
    try:
        store = solo_accounts.open_accounts(settings)
    except solo_accounts.AccountsUnusable as exc:
        print(f"로그인 정보를 확인하지 못해 시작하지 않았습니다: {exc}", file=sys.stderr, flush=True)
        print("accounts-unreadable", flush=True)
        sys.exit(1)
    if desktop:
        desktop_cli.sweep_leftovers(args.data)
    media = media_process.restrict_to(args.data)
    shared_pc = getattr(args, "shared_pc", False)
    def account_role(account_id):
        if store is None or not desktop:
            return "solo"
        who = store.user_by_id(account_id) if account_id else None
        if who is None or who["status"] != "active":
            return "blocked"
        return "guest" if access.GUEST_GROUP in who["groups"] else "member"

    keys = desktop_ai.ApiKeys(
        (secret_store.default_store() if store is None else secret_store.shared_store()) if desktop else None,
                              shared_pc=shared_pc)
    account_keys = desktop_ai.AccountKeys(
        secret_store.account_store, lambda account_id: account_role(account_id) == "member",
    ) if desktop and store is not None else None
    if account_keys is not None:
        try:
            solo_setup.migrate_legacy_key(args.data)
        except (OSError, UnicodeError, onboarding.OnboardingCorruptError):
            print("이전 Gemini 키를 별도로 보관하지 못했습니다. 앱을 다시 시작하면 다시 시도합니다.", file=sys.stderr, flush=True)
    db_store = secret_store.database_store() if desktop else None
    databases = desktop_database.Databases(db_store, shared_pc=shared_pc, roots_dir=args.data if desktop else None)
    tool_env = desktop_cli.tool_environment(getattr(args, "tool_env", None) or os.environ)
    if desktop:
        desktop_cli.sweep_leftovers(desktop_cli.private_runs_root(tool_env))
    if desktop and shared_pc and store is None:
        solo_setup.forget_api_transcription(args.data, secret_store.default_store())
        try:
            if db_store is not None:
                db_store.delete()
        except OSError:
            print("공용 PC에 저장된 데이터베이스 연결을 지우지 못했습니다. 이번 실행에서는 쓰지 않습니다.", file=sys.stderr, flush=True)

    user = account["user"]
    app = SimpleNamespace(args=args, account=account, desktop=desktop, user=user, shared_pc=shared_pc,
                          keys=keys, account_keys=account_keys, account_role=account_role,
                          databases=databases, tool_env=tool_env, inherited_org=inherited_org,
                          onboarding_lock=threading.Lock(), login_lock=threading.Lock(), digest=digest,
                          devices=None, search_index=None, pc_only=set(), sign_in_pending=False, app_mark=secrets.token_urlsafe(32))
    app.secret_matches = lambda secret: secret_matches(app, secret)
    backend = app.backend = SoloServer(
        args.data / "recordings", args.model, data=args.data,
        api_key=lambda account_id=None: solo_setup.transcription_key(app, account_id),
        ai=lambda account_id=None: solo_setup.authoring_ai(app, account_id),
        account_role=account_role, isolated_keys=account_keys is not None,
        voice_credential=lambda account_id: solo_setup.transcription_credential(app, account_id),
        reference=databases.reference_if_confirmed if desktop else (lambda query, provider, cancel: ("", "")),
        excerpts_token=databases.confirmation_token)
    web.configure(backend_factory=lambda: backend, identity=lambda _: {"id": user, "name": user},
                  photos=_NoPhotos(), repo_root=root, markdown_render=markdown_html, security=markdown_html,
                  publisher=solo_wiki.FolderPublisher(args.data))
    web.configure_developer(enabled=getattr(args, "developer", False))
    web._wire_live(backend)
    backups = None
    if not shared_pc:
        restic = root / "bin/restic.exe" if desktop else None
        if not desktop:
            restic = backup_service.find_restic()
        elif restic.is_file() and (root / "RESTIC-THIRD-PARTY-NOTICES.txt").is_file():
            restic = str(restic)
        else:
            restic = None
        backups = backup_service.BackupService(
            args.data, restic=restic, backend=lambda: backend, guard=getattr(args, "data_guard", None))
    web.configure_backup(backups)
    access.follow_pc_only(lambda: app.pc_only)
    if shared_pc or (store is not None and not desktop):
        device_endpoint = None
    elif desktop:
        app.devices = PersonalDevices(args.data, backend, accounts=store)
        if device_endpoint and len(device_endpoint) >= 5:
            app.devices.bind_ip = device_endpoint[0]
            app.devices.leaf_cert_pin = device_endpoint[4]
    devices = app.devices
    app.assets = {p.name: p for p in args.dist.iterdir() if p.suffix in _TYPES}
    app.sessions = Sessions(lambda token: devices.invalidate(token) if devices else None)
    if store is None:
        handler = type("ConfiguredSoloHandler", (SoloHandler,), {"app": app})
        if devices:
            devices.sockets = _SocketRegistry()
    else:
        try:
            app.pc_only = read_pc_only(args.data / "pc-only.json")
        except (OSError, ValueError):
            app.pc_only = None
        handler = configure_local_sign_in(settings, app.assets, store, type(
            "ConfiguredSignedInHandler", (solo_accounts.SignedInHandler,), {"app": app}))
        if devices:
            devices.sockets = handler.sockets
            if devices.policy_ok:
                app.pc_only = devices.private
    phone_handler = type("ConfiguredPhoneHandler", (PhoneHandler,), {"app": app})

    if devices is not None and not device_endpoint and not getattr(args, "no_phone_qr", False):
        from realminute.phone_tls import Listener
        devices.attach_listener(Listener(server_class, phone_handler))
        if devices.policy_ok and devices.listener_enabled:
            try:
                devices.listener.start()
            except ImportError:
                print("휴대폰 연결에는 cryptography 패키지가 필요합니다. 리스너를 끈 상태로 실행합니다.", file=sys.stderr, flush=True)
            except Exception:
                print("휴대폰 연결 리스너를 시작하지 못했습니다. 네트워크를 확인한 뒤 다시 켜세요.", file=sys.stderr, flush=True)

    monitor_stop = threading.Event() if desktop else None
    monitor_thread = None
    try:
        with ExitStack() as resources:
            try:
                http = resources.enter_context(server_class(("127.0.0.1", args.port), handler))
            except OSError:
                if not desktop:
                    raise
                print("port-unavailable", flush=True)
                sys.exit(1)
            app.host = f"127.0.0.1:{http.server_port}"
            app.origin = f"http://{app.host}"
            app.cookie_name = f"rm_{http.server_port}"
            if device_endpoint:
                bind, port, public_host, tls, *_extra = device_endpoint

                def start_endpoint():
                    device_http = resources.enter_context(server_class((bind, port), phone_handler))
                    device_host = public_host.lower()
                    if device_http.server_port != 443:
                        device_host += f":{device_http.server_port}"
                    device_http.phone_host = device_host
                    device_http.socket = tls.wrap_socket(device_http.socket, server_side=True, do_handshake_on_connect=False)
                    thread = threading.Thread(target=device_http.serve_forever, daemon=True)
                    thread.start()
                    resources.callback(device_http.shutdown)
                    if devices is not None:
                        devices.address = f"https://{device_host}/mobile"
                        devices.start_endpoint = None

                if store is None or (devices.policy_ok and devices.has_paired()):
                    start_endpoint()
                else:
                    devices.start_endpoint = start_endpoint
            remote = desktop and store is not None and store.setting("public_host")
            print(app.origin + (" remote-access=on" if remote else ""), flush=True)
            if backups is not None:
                backups.start()
            bundled = root / "bin/llama-server.exe"
            app.search_index = source_index.start(
                args.data, lambda: backend,
                server_exe=(bundled if bundled.is_file() else None) if desktop else source_index.find_llama(),
                per_person=lambda: shared_pc or store is not None or app.sign_in_pending)
            if desktop:
                monitor_thread = threading.Thread(
                    target=_watch_stdin,
                    args=(sys.stdin, monitor_stop, http.shutdown),
                    daemon=True)
                monitor_thread.start()
            http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if monitor_thread is not None:
            monitor_stop.set()
            if monitor_thread.is_alive():
                monitor_thread.join(timeout=2.0)
        if app.search_index is not None:
            app.search_index.close()
        if backups is not None:
            backups.close()
        if devices is not None:
            devices.close()
        media.close()
        backend.shutdown()
        backend.job_runner.close(timeout=None)
        if store is not None:
            store.close()
