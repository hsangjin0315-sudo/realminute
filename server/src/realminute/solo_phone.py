from __future__ import annotations

from http.cookies import CookieError, SimpleCookie
import hmac
from urllib.parse import parse_qs, unquote

from realminute.failure_cause import public_error
from realminute.personal_devices import AccountError, WEB_COOKIE
from realminute.recording import SessionDamagedError, defer_live_updates

MOBILE_REPLY_KEYS = (
    "ok", "session_id", "job_id", "error", "reason", "retryable", "deduplicated",
    "pc_id", "pc_identity_pub", "device_id", "account_scope",
    "session_token", "session_expires_at", "server_nonce", "server_sig", "leaf_cert_pin",
    "rows", "can_author", "scope", "stage", "version", "html", "text", "revision",
    "receipts", "complete", "status", "missing", "missing_ranges", "block",
    "bytes_written", "chunks_received", "expected_seq",
    "dedup", "conflict", "rejected", "recovered", "stopped",
)

_WEB_GET = frozenset("/api/meetings/" + name for name in (
    "attachment", "attachments", "attendee-directory", "audio", "authoring-choices", "chat", "compare",
    "device-profile", "facets", "hwpx/download", "hwpx/status", "inputs", "job", "live", "minutes", "minutes/brief",
    "minutes/download", "minutes/html", "minutes/review-changes", "minutes/share-brief", "minutes/trace",
    "minutes/versions", "pending", "photo", "photos", "profile-options", "projects", "recovery/audio",
    "recovery/status", "session", "sessions", "transcript/download", "transcript/segments", "wiki/status", "ws"))
_WEB_POST = frozenset("/api/meetings/" + name for name in (
    "answer", "attachment", "cancel", "chunk", "delete", "discard", "finalize-received", "hwpx/render",
    "info/undo", "memo", "minutes/confirm", "minutes/edit", "minutes/preview", "minutes/restore-shared",
    "minutes/share-brief", "pause", "questions/dismiss", "recovery/analyze", "recovery/apply", "restore",
    "review/resume", "revise", "start", "stop", "stop-stalled", "transcribe", "trim", "trim/suggest", "upload",
    "transcript/highlight", "wiki/approve", "wiki/request", "wiki/resume", "wiki/withdraw"))


def web_dispatch(handler, parsed):
    path, devices = parsed.path, handler.app.devices
    cookie = SimpleCookie()
    try:
        cookie.load(handler.headers.get("Cookie", ""))
    except CookieError:
        pass
    if WEB_COOKIE not in cookie:
        handler._discard_unread_body()
        return handler._err(404, "경로를 찾을 수 없습니다.")
    device_id, csrf, refused = devices.web_session(cookie[WEB_COOKIE].value, handler)
    if refused:
        handler._discard_unread_body()
        return handler._err(*refused)
    handler.web_device = device_id
    handler.web_csrf = csrf
    if handler.phone_user:
        uid = handler.phone_user["id"]
        page = handler.headers.get("X-RealMinute-Page-User")
        if page is not None and unquote(page) != uid:
            handler._discard_unread_body()
            return handler._err(401, "휴대폰에서 다시 연결하세요.")
        if path == "/auth/session" and handler.command == "GET":
            return handler._write_json(200, {"ok": True, "user": uid, "csrf": csrf})
        if handler.command != "GET" and path != "/logout" and (
                path in _WEB_POST or path == "/api/meetings/attachment"):
            if (handler.headers.get_all("Origin") != ["https://" + handler.server.phone_host]
                    or handler.headers.get_all("X-CSRF-Token") != [csrf]):
                handler._discard_unread_body()
                return handler._err(403, "화면을 새로 열고 다시 시도하세요.")
    with handler.watching_body():
        return _web_route(handler, parsed, csrf)


def _web_route(handler, parsed, csrf):
    path, devices, device_id = parsed.path, handler.app.devices, handler.web_device
    params = parse_qs(parsed.query, keep_blank_values=True)
    if handler.command == "GET":
        if path in ("/", "/meetings"):
            return handler.app_page(csrf, pc_window=False)
        if path == "/api/meetings/intake-key":
            return handler._write_json(200, {"ok": True, "enabled": False})
        if path in _WEB_GET and handler._route_meetings_get(path, params, parsed):
            return
    elif handler.command == "POST":
        if path == "/logout":
            size = handler.headers.get("Content-Length", "")
            form = parse_qs(handler.rfile.read(int(size)).decode(errors="replace")) \
                if size.isascii() and size.isdigit() and int(size) < 4096 else {}
            if not hmac.compare_digest(form.get("csrf", [""])[0].encode(), csrf.encode()):
                return handler._err(403, "화면을 새로 열고 다시 시도하세요.")
            devices.end_web_session(device_id, handler.web_generation)
            return handler.redirect_signed_out()
        if path in _WEB_POST and handler._route_meetings_post(parsed):
            return
    elif path == "/api/meetings/attachment" and handler._route_meetings_delete(parsed):
        return
    handler._discard_unread_body()
    return handler._err(404, "경로를 찾을 수 없습니다.")


def mobile_dispatch(handler, parsed):
    path, devices = parsed.path, handler.app.devices
    if path.removeprefix("/mobile") in ("/api/my-key", "/api/ai-keys"):
        handler.close_connection = True
        if getattr(handler, "headers", None):
            handler._discard_unread_body()
        return handler._err(404, "경로를 찾을 수 없습니다.")
    if not devices:
        return handler._err(401, "PC에서 회의 화면을 여세요.")
    if handler.app.sign_in_pending:
        handler._discard_unread_body()
        return handler._err(503, "로그인을 켰습니다. 앱을 다시 시작하세요.")
    if handler.command == "GET" and handler.send_asset(path):
        return
    if handler.command == "POST" and path == "/mobile/pair":
        return devices.pair(handler)
    if handler.command == "POST" and path == "/mobile/pair/hello":
        return devices.pair_hello(handler)
    if handler.command == "POST" and path == "/mobile/auth/challenge":
        return devices.auth_challenge(handler)
    if handler.command == "POST" and path == "/mobile/auth/token":
        return devices.auth_token(handler)
    if handler.command == "POST" and path == "/mobile/web/session":
        return devices.open_web_session(handler)
    if not path.startswith("/mobile/"):
        return web_dispatch(handler, parsed)
    route = path.removeprefix("/mobile")
    params = parse_qs(parsed.query, keep_blank_values=True)
    try:
        if handler.command == "POST" and route in ("/recording/start", "/recording/stop", "/upload"):
            return _save_input(handler, devices, route, params)
        return devices.route(handler, route, params)
    except SessionDamagedError as exc:
        handler.mobile_reply = True
        return handler._write_json(409, exc.reply)
    except AccountError as exc:
        return devices._reply(handler, exc.status, {"ok": False, "reason": "account_mismatch", "error": public_error(exc)})


def _save_input(handler, devices, route, params):
    write, replies = handler._write_json, []
    handler._write_json = lambda status, payload: replies.append((status, payload))
    try:
        with defer_live_updates():
            saved = devices.route(handler, route, params)
        (status, payload), = replies
        if route == "/upload" and status == 200 and (not saved or saved != payload.get("session_id")):
            raise OSError("upload receipt unavailable")
    except (OSError, ValueError):
        status, payload = 503, {"ok": False, "reason": "device_store_unavailable", "retryable": True,
                                "error": "녹음 접수를 마치지 못했습니다. 저장 공간을 확인한 뒤 다시 보내세요."}
    finally:
        handler._write_json = write
    write(status, payload)
