from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "server" / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "server" / "src"))

from realminute import fileio  # noqa: E402
from realminute.auto_intake import (  # noqa: E402
    FolderAutoIntake, IntakeConfig, IntakeError, IntakeScopeChanged, RetryableIntakeError,
)

_MIME = {
    ".aac": "audio/aac", ".flac": "audio/flac", ".m4a": "audio/mp4", ".mp3": "audio/mpeg",
    ".mp4": "video/mp4", ".ogg": "audio/ogg", ".opus": "audio/opus", ".wav": "audio/wav",
    ".webm": "audio/webm", ".wma": "audio/x-ms-wma",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_http = urllib.request.build_opener(_NoRedirect)


def _principal(api_url: str, headers: dict) -> str:
    request = urllib.request.Request(api_url + "/api/meetings/device-profile", headers=headers)
    try:
        with _http.open(request, timeout=10) as response:
            body = json.load(response)
    except (OSError, ValueError):
        return ""
    value = body.get("principal") if isinstance(body, dict) else None
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        return ""
    return value if value != hashlib.sha256(b"").hexdigest() else ""


def post_upload(api_url: str, upload_key: str, path: Path, *, title: str = "",
                headers: dict | None = None, principal: str = "") -> dict:
    mime = _MIME.get(path.suffix.lower(), "application/octet-stream")
    query = urllib.parse.urlencode({"upload_key": upload_key, "title": title or path.stem,
                                    "mime_type": mime, "device_principal": principal})
    request_headers = {"Content-Type": mime, "X-Requested-With": "XMLHttpRequest"}
    request_headers.update(headers or {})
    url = api_url.rstrip("/") + "/api/meetings/upload?" + query
    data = fileio.read_session_bytes(path, session_root=Path(path.absolute().anchor))
    if upload_key != "auto-" + hashlib.sha256(data).hexdigest():
        raise RetryableIntakeError("음성이 바뀌었습니다. 쓰기가 끝나면 다시 보냅니다.")
    request = urllib.request.Request(url, data=data, headers=request_headers, method="POST")
    try:
        with _http.open(request, timeout=120) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            body = {}
        message = body.get("error") or str(exc)
        if exc.code >= 500 or body.get("retryable"):
            raise RetryableIntakeError(message) from exc
        raise IntakeError(message) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RetryableIntakeError(str(exc)) from exc
    if not isinstance(body, dict) or not body.get("ok"):
        message = body.get("error") if isinstance(body, dict) else "invalid intake response"
        if isinstance(body, dict) and body.get("retryable"):
            raise RetryableIntakeError(str(message))
        raise IntakeError(str(message))
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watched-folder auto intake for finished audio files")
    parser.add_argument("--folder", help="explicit single local folder (default: MINUTES_AUTO_INTAKE_DIR; off when unset)")
    parser.add_argument("--state-dir", help="private ledger and quarantine directory")
    parser.add_argument("--api", default="http://127.0.0.1:8877", help="meeting server base URL")
    parser.add_argument("--headers-file", help="JSON file with extra request headers, such as a session cookie")
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between polls")
    parser.add_argument("--status", action="store_true", help="print status and exit")
    parser.add_argument("--once", action="store_true", help="run one poll and exit")
    args = parser.parse_args(argv)
    environ = dict(os.environ)
    if args.folder is not None:
        environ["MINUTES_AUTO_INTAKE_DIR"] = args.folder
    if args.state_dir is not None:
        environ["MINUTES_AUTO_INTAKE_STATE_DIR"] = args.state_dir
    config = IntakeConfig.from_env(environ=environ)
    if config.folder is None:
        print(json.dumps(FolderAutoIntake(config).status(), ensure_ascii=False))
        return 0
    api = args.api.rstrip("/")
    headers = json.loads(Path(args.headers_file).read_text(encoding="utf-8")) if args.headers_file else {}
    principal = _principal(api, headers)
    scope = hashlib.sha256(f"{api}\0{principal}".encode()).hexdigest() if principal else ""

    def check_account():
        if _principal(api, headers) != principal:
            raise IntakeScopeChanged

    def submit(key, path, sha, title):
        check_account()
        try:
            return post_upload(api, key, path, title=title, headers=headers, principal=principal)
        finally:
            check_account()

    watcher = FolderAutoIntake(replace(config, submit=submit, scope=scope))
    status = watcher.status()
    if not status["enabled"]:
        status["error"] = ("서버와 로그인 상태를 확인한 뒤 다시 실행하세요." if not principal else
                           "이 폴더의 접수 기록을 확인할 수 없습니다. 원래 서버와 계정으로 다시 실행하세요.")
    print(json.dumps(status, ensure_ascii=False), flush=True)
    if not status["enabled"]:
        return 1
    if args.status:
        return 0
    try:
        while True:
            events = watcher.poll_once() + watcher.retry_quarantined()
            if events or args.once:
                check_account()
                print(json.dumps(events, ensure_ascii=False), flush=True)
            if args.once:
                return 0
            time.sleep(args.interval)
            check_account()
    except IntakeScopeChanged:
        print(json.dumps({"enabled": False, "error": "원래 계정으로 로그인한 뒤 다시 실행하세요."},
                         ensure_ascii=False))
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
