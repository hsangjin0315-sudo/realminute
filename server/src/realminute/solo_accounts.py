from __future__ import annotations

from http import HTTPStatus
from http.cookies import SimpleCookie
import hmac
import ipaddress
import logging
import os
import re
import shlex
import socket
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from realminute import access, desktop_cli, onboarding, personal_devices, solo_setup, solo_wiki, web
from realminute.accounts import AccountError, AccountStore, InvalidTokenError
from realminute.failure_cause import public_error, safe_to_show
from realminute.teamserver import (TeamHandler, _cookie_token, _make_store, _set_cookie_header, _strict_origin_ok,
                                   door)

APP_SESSION_SEC = 400 * 24 * 3600
APP_COOKIE = "rm_app"
_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63})+")

PAGE_FEATURES = ("review", "materials", "wiki")


def page_features(data: Path) -> tuple[str, ...]:
    return (*PAGE_FEATURES, "wiki-menu") if solo_wiki.load(data).get("wiki_dir") else PAGE_FEATURES


class AccountsUnusable(Exception):
    pass


def settings_for(data: Path, *, developer: bool) -> dict:
    recordings = data / "recordings"
    return {"mode": "local", "admin_groups": ["admin"], "approver_groups": [], "trust_proxy": True,
            "trust_proxy_hops": 1, "allow_web_setup": False, "developer": developer,
            "recordings_dir": recordings, "auth_dir": recordings / "_auth"}


def reset_command(data: Path, *, windows: bool = os.name == "nt") -> str:
    script = str(Path(sys.argv[0]).resolve())
    if not windows:
        return shlex.join([sys.executable, "-I", "-B", "-X", "utf8", script, "--data", str(data),
                           "--reset-password"]) + " 이메일"

    def quoted(path: str) -> str:
        home = os.environ.get("LOCALAPPDATA", "")
        inside = bool(home) and path.lower().startswith(home.lower() + "\\")
        rest = re.sub(r'([`$"])', r"`\1", path[len(home):] if inside else path)
        return f'"{"$env:LOCALAPPDATA" if inside else ""}{rest}"'

    return f'& {quoted(sys.executable)} -I -B -X utf8 {quoted(script)} --reset-password 이메일'


def adopt_meetings(store: AccountStore, recordings: Path) -> None:
    admins = [user for user in store.list_users()
              if store.admin_group in user["groups"] and user["status"] != "deleted"]
    if not admins:
        raise AccountsUnusable("계정은 있지만 관리자가 없습니다.")
    projects = access.read_projects(recordings)
    if projects is None:
        raise AccountsUnusable("프로젝트 파일을 읽지 못했습니다.")
    if not projects.get("orphan_owner"):
        access.change_projects(recordings, lambda data: data.__setitem__("orphan_owner", admins[0]["id"]))


def open_accounts(settings: dict) -> AccountStore | None:
    recordings, database = settings["recordings_dir"], settings["auth_dir"] / "accounts.sqlite"
    try:
        projects = access.read_projects(recordings)
        store = _make_store(settings) if database.is_file() else None
        if store is not None and not store.user_count():
            store.close()
            store = None
        if store is None:
            if settings["auth_dir"].exists() and projects is None:
                raise AccountsUnusable("프로젝트 파일을 읽지 못했습니다.")
            if (projects or {}).get("orphan_owner"):
                raise AccountsUnusable("계정 파일이 없어졌습니다.")
            return None
        adopt_meetings(store, recordings)
        return store
    except AccountsUnusable:
        raise
    except Exception as exc:
        raise AccountsUnusable("계정 파일을 읽지 못했습니다.") from exc


def public_host(address: str) -> str:
    """`https://name[:port]` as the Host header a browser sends for it."""
    text = address.strip().lower()
    parsed = urlparse(text if "://" in text else "https://" + text)
    try:
        port, name = parsed.port, parsed.hostname or ""
    except ValueError:
        port, name = None, ""
    try:
        loopback = ipaddress.ip_address(name).is_loopback or ipaddress.ip_address(name).is_unspecified
    except ValueError:
        loopback = False
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or loopback or not _HOST.fullmatch(name)):
        raise safe_to_show(ValueError("https:// 로 시작하는 접속 주소만 붙여 넣으세요. 예: https://my-pc.tail1234.ts.net"))
    return name if port in (None, 443) else f"{name}:{port}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def check_address(host: str) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(f"https://{host}/healthz", timeout=10) as answer:
            if answer.read(64).startswith(b'{"ok": true'):
                return ""
            return "그 주소에서 다른 프로그램이 답했습니다. 붙여 넣은 주소를 확인하세요."
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return "주소가 다르다고 거절됐습니다. 저장한 주소와 프록시의 Host 설정을 확인하세요."
        return "그 주소가 이 PC의 앱에 닿지 못합니다. 복사한 명령의 포트 번호를 확인하세요."
    except (urllib.error.URLError, OSError) as exc:
        cause = getattr(exc, "reason", exc)
        if isinstance(cause, socket.gaierror):
            return "주소를 찾지 못했습니다. 붙여 넣은 주소와 이 PC의 Tailscale(VPN) 연결을 확인하세요."
        if isinstance(cause, ssl.SSLError):
            return "HTTPS 인증서를 확인하지 못했습니다. Tailscale의 HTTPS 인증서를 켰는지 확인하세요."
        return "연결되지 않습니다. 복사한 명령을 이 PC에서 실행했는지 확인하세요."


def active_work_reason(backend) -> str:
    if any(session.status == "recording" and not session.recording_stalled()
           for session in list(backend.session_manager.sessions.values())):
        return "녹음 중인 회의가 있습니다. 녹음을 마친 뒤 다시 시도하세요."
    if backend.job_store.has_active(("queued", "running", "authoring")):
        return "전사나 회의록 작성이 진행 중입니다. 끝난 뒤 다시 시도하세요."
    return ""


class AccessApiMixin:

    def access_state(self, **extra):
        store, app = self.account_store, self.app
        host = store.setting("public_host") if store else ""
        paired = bool(app.devices and app.devices.has_paired())
        return self._write_json(200, {
            "ok": True, "accounts": store is not None, "public_url": f"https://{host}" if host else "",
            "command": f"tailscale serve --bg http://{app.host}", "paired_phones": paired,
            "reset_command": reset_command(app.args.data), **extra})

    def access_api(self, csrf):
        if self.command == "GET":
            return self.access_state()
        if self.command != "POST":
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        payload = self.setup_body(csrf)
        if payload is None:
            return
        action, store = payload.get("action"), self.account_store
        if action == "admin":
            if store is not None:
                return self._err(409, "이미 관리자 계정이 있습니다.")
            return self._create_admin(payload)
        if store is None:
            return self._err(409, "관리자 계정을 먼저 만드세요.")
        if action == "recovery":
            return self.access_state(recovery_code=store.issue_recovery_code(self._local_session()[0]["id"]))
        if action == "check":
            host = store.setting("public_host")
            if not host:
                return self._err(400, "접속 주소를 먼저 저장하세요.")
            problem = check_address(host)
            return self._err(409, problem) if problem else self.access_state(reached=True)
        if action == "restart":
            busy = active_work_reason(self.app.backend)
            return self._err(409, busy) if busy else self._write_json(200, {"ok": True})
        if action not in ("address", "off"):
            return self._err(400, "지원하지 않는 요청입니다.")
        try:
            host = public_host(str(payload.get("url") or "")) if action == "address" else ""
        except ValueError as exc:
            return self._err(400, public_error(exc))
        busy = active_work_reason(self.app.backend)
        if busy:
            return self._err(409, busy)
        store.set_setting("public_host", host)
        self.sockets.close_all()
        return self.access_state()

    def _create_admin(self, payload):
        app = self.app
        busy = active_work_reason(app.backend)
        if busy:
            return self._err(409, busy)
        settings = settings_for(app.args.data, developer=False)
        if access.read_projects(settings["recordings_dir"]) is None:
            return self._err(409, "프로젝트 파일을 읽지 못해 계정을 만들지 않았습니다.")
        store = _make_store(settings)
        try:
            try:
                user = store.bootstrap_admin(*(str(payload.get(key) or "") for key in ("email", "name", "password")))
            except AccountError as exc:
                return self._err(400, public_error(exc))
            app.sign_in_pending = True
            if app.search_index is not None:
                try:
                    app.search_index.disconnect()
                except OSError:
                    logging.getLogger(__name__).warning("could not finish disconnecting the source folder")
            if app.devices:
                app.devices.close()
            adopt_meetings(store, settings["recordings_dir"])
            code = store.issue_recovery_code(user["id"])
            reply = {"ok": True, "recovery_code": code, "reset_command": reset_command(app.args.data)}
            if app.desktop and app.keys.supported:
                try:
                    with app.onboarding_lock:
                        solo_setup.migrate_legacy_key(app.args.data, first_admin=user["id"])
                except (OSError, UnicodeError, onboarding.OnboardingCorruptError):
                    reply["key_warning"] = "Gemini 키를 옮기지 못했습니다. 로그인한 뒤 내 계정에서 키를 다시 등록하세요."
        finally:
            store.close()
        return self._write_json(200, reply)


class SignedInHandler(AccessApiMixin, solo_setup.SetupApiMixin, TeamHandler):
    app = None
    door = None

    def parse_request(self):
        if not super().parse_request():
            return False
        self.door = door(self.headers, {self.app.host}, self.account_store.setting("public_host"))
        if self.door is None:
            self._discard_unread_body()
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "안내받은 접속 주소로 다시 여세요."})
            return False
        return True

    def _meet_identity(self) -> dict:
        who = super()._meet_identity()
        if not who or self.door == "this_pc":
            return who
        return {**who, "kept_here": self.app.pc_only}

    def _meet_backend_or_503(self):
        if self.door != "this_pc" and self.app.pc_only is None:
            self._err(503, "기기 또는 PC 전용 회의 설정을 읽지 못했습니다.")
            return None
        return super()._meet_backend_or_503()

    def _app_window(self) -> bool:
        if self.door != "this_pc":
            return False
        jar = SimpleCookie()
        jar.load(self.headers.get("Cookie") or "")
        return APP_COOKIE in jar and hmac.compare_digest(jar[APP_COOKIE].value, self.app.app_mark)

    def _session_ttl(self) -> int:
        return APP_SESSION_SEC if self._app_window() else super()._session_ttl()

    def _replace_window_session(self):
        if self._app_window():
            self._end_session()

    def _end_session(self):
        devices = self.app.devices
        if not devices:
            return super()._end_session()
        with devices.lock:
            pair = self._local_session()
            super()._end_session()
            if pair:
                devices.cancel_pending(pair[0]["id"], pair[1]["id"])

    def _end_account_access(self, uid):
        try:
            if self.app.devices:
                self.app.devices.revoke_account(uid)
        finally:
            super()._end_account_access(uid)

    def _reset_password(self, token: str, password: str) -> str:
        if self.door != "this_pc":
            return super()._reset_password(token, password)
        uid = self.account_store.reset_password_with_unexpiring_code(token, password)
        if not uid:
            raise InvalidTokenError("복구 코드를 사용할 수 없습니다. 코드를 다시 확인하거나 이 PC의 재설정 명령을 실행하세요.")
        return uid

    def _reset_way(self) -> dict[str, str]:
        if self.door != "this_pc":
            return super()._reset_way()
        return {"reset": "code" if self.account_store.kept_user_count() == 1 else "promote",
                "reset-command": reset_command(self.app.args.data)}

    def _promote(self) -> None:
        if not _strict_origin_ok(self, self.settings["trust_proxy"]):
            return self._meet_reject_csrf()
        body = self._read_body_or_error()
        if body is None:
            return
        rl_key = f"reset:{self._request_ip()}"
        checked = self._check_rate_limit(rl_key, bucket="reset")
        if checked is None:
            return
        try:
            self.account_store.promote_with_recovery_code(str(body.get("token") or ""), str(body.get("email") or ""))
        except AccountError as exc:
            self._record_rate_failure(*checked)
            return self._err(HTTPStatus.BAD_REQUEST, public_error(exc))
        except OSError:
            return self._err(HTTPStatus.SERVICE_UNAVAILABLE,
                             "기록을 남기지 못해 관리자로 올리지 않았습니다. 저장 공간을 확인한 뒤 다시 시도하세요.")
        self._reset_rate_limit(rl_key)
        self._write_json(HTTPStatus.OK, {"ok": True})

    def _refuse_promote_elsewhere(self) -> bool:
        if self.door == "this_pc":
            return False
        self._discard_unread_body()
        self._err(HTTPStatus.FORBIDDEN, "복구 코드는 서버 PC에서만 쓸 수 있습니다.")
        return True

    def _launch(self):
        if not self.app.secret_matches(self.headers["X-App-Start"]):
            return self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "앱을 다시 시작하세요."})
        cookies = [("Set-Cookie", f"{APP_COOKIE}={self.app.app_mark}; HttpOnly; SameSite=Strict; Path=/")]
        token = _cookie_token(self, True)
        if token and self.account_store.resolve_session(token):
            self.account_store.extend_session(token, APP_SESSION_SEC)
            cookies.append(("Set-Cookie", _set_cookie_header(token, secure=False, max_age=APP_SESSION_SEC)))
        return self._redirect("/", extra_headers=cookies)

    def _page(self, who: dict) -> str:
        host = self.account_store.setting("public_host")
        backup = ["backup"] if web.backup_service() and self._meet_may_back_up() else []
        data = {"features": " ".join([*page_features(self.app.args.data), *web.PRODUCT_FEATURES, *backup,
                                      *(["hwpx"] if web.hwpx_available() else [])])}
        if host:
            data["public-origin"] = f"https://{host}"
        if self.app.desktop and self.app.account_keys is not None and self.app.account_role(who["id"]) == "member":
            data["personal-key"] = "1"
        if self.app.desktop and self.door == "this_pc":
            data["phone-link"] = "1" if self._app_window() and self.app.devices and self.app.devices.listener else "closed"
            if self.account_store.admin_group in (who.get("groups") or ()):
                data.update({"onboarding": "1",
                             "product": "RealMinute · AI 작성"
                             if solo_setup.authoring_ai(self.app)[1] else "RealMinute · AI 작성 꺼짐"})
        return super()._page(who, data)

    def _meet_may_set_choices(self) -> bool:
        return False

    # This install does not read saved authoring choices, so saving them would change nothing.
    def _handle_meet_save_choices(self) -> None:
        self._discard_unread_body()
        self._err(HTTPStatus.FORBIDDEN, "이 설치에서 AI 작성은 첫 설정에서 고릅니다.")

    def _setup_route(self, path: str):
        if path == "/api/personal-devices" and self.app.devices and self._app_window():
            if self._signed_in():
                try:
                    self.app.devices.manage(self)
                except (OSError, ValueError, sqlite3.Error, personal_devices.AccountError):
                    self._err(503, "계정 또는 기기 상태를 확인할 수 없습니다.")
            return True
        handlers = {"/api/onboarding": self.onboarding_api, "/api/authoring": self.authoring_api,
                    "/api/wiki-folder": self.wiki_folder_api, "/api/source-folder": self.source_folder_api,
                    "/api/ai-keys": self.ai_keys_api, "/api/database": self.database_api,
                    "/api/database/test": lambda csrf: self.database_api(csrf, testing=True),
                    "/api/ai-tools": self._ai_tools, "/api/access": self.access_api}
        route = handlers.get(path) if self.app.desktop else None
        if route is None:
            return None
        pair = self._local_session()
        if pair is None:
            self._discard_unread_body()
            self._write_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "로그인한 뒤 다시 시도하세요."})
        elif self.door != "this_pc" or self.account_store.admin_group not in pair[0]["groups"]:
            self._discard_unread_body()
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "이 PC의 관리자만 바꿀 수 있습니다."})
        else:
            route(pair[1]["csrf_token"])
        return True

    def _my_key_route(self, path):
        if path != "/api/my-key" or self.app.account_keys is None:
            return False
        pair = self._local_session()
        if pair is None:
            self._discard_unread_body()
            self._err(401, "로그인한 뒤 다시 시도하세요.")
        elif (self.app.account_role(pair[0]["id"]) != "member"
              or not _strict_origin_ok(self, self.settings["trust_proxy"])):
            self._discard_unread_body()
            self._err(403, "이 접속에서는 API 키를 관리할 수 없습니다.")
        else:
            self.my_key_api(pair[0]["id"], pair[1]["csrf_token"])
        return True

    def _delete_user_credentials(self, user_id):
        if self.app.account_keys is not None:
            self.app.account_keys.delete(user_id, if_allowed=False)

    def _ai_tools(self, _csrf):
        if self.command != "GET":
            return self._err(405, "지원하지 않는 요청 방식입니다.")
        tools = desktop_cli.describe(self.app.tool_env, shared_pc=self.app.shared_pc)
        return self._write_json(200, {"ok": True, "tools": tools})

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if (self.app.desktop and path == "/launch" and self.door == "this_pc"
                and self.headers.get("X-App-Start")):
            return self._launch()
        if path == "/promote":
            return None if self._refuse_promote_elsewhere() else self._write_auth_screen("promote")
        if not self._my_key_route(path) and not self._setup_route(path):
            super().do_GET()

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/auth/promote":
            return None if self._refuse_promote_elsewhere() else self._promote()
        if not self._my_key_route(path) and not self._setup_route(path):
            super().do_POST()

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path
        if not self._my_key_route(path) and not self._setup_route(path):
            super().do_DELETE()

    def do_PATCH(self):  # noqa: N802
        if not self._setup_route(urlparse(self.path).path):
            self._write_json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False})
