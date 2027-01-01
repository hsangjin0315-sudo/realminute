import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import sys
import signal
import sqlite3
from http.server import ThreadingHTTPServer
from socketserver import TCPServer

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_WEB_ASSETS = ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js")
sys.path.insert(0, str(ROOT / "server/src"))
sys.path.insert(0, str(ROOT / "connect/src"))
from realminute.markdown_html import render  # noqa: E402,F401


def digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=32768, r=8, p=1,
                          maxmem=64 * 1024 * 1024).hex()


class LoopbackServer(ThreadingHTTPServer):
    request_queue_size = 128

    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


def forget_api_transcription(data, store):
    from realminute import solo_setup

    solo_setup.forget_api_transcription(data, store)


def serve(args, account, desktop=False, *, device_endpoint=None):
    from realminute import solo

    solo.serve(args, account, desktop, device_endpoint=device_endpoint, server_class=LoopbackServer,
               digest=digest, root=ROOT)


def backup_main(argv):
    from realminute import data_backup
    from realminute.fileio import LocalDataBusy

    parser = argparse.ArgumentParser(prog="local_server.py backup")
    parser.add_argument("--data", type=Path, required=True)
    tool = parser.add_mutually_exclusive_group(required=True)
    tool.add_argument("--desktop", action="store_true")
    tool.add_argument("--restic", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    register = actions.add_parser("register")
    register.add_argument("destination", type=Path)
    register.add_argument("repository_id")
    register.add_argument("daily_at")
    actions.add_parser("run")
    verify = actions.add_parser("verify")
    verify.add_argument("target", type=Path)
    verify.add_argument("snapshot")
    args = parser.parse_args(argv)
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        if args.desktop:
            restic = ROOT / "bin/restic.exe"
            notice = ROOT / "RESTIC-THIRD-PARTY-NOTICES.txt"
            if not notice.is_file() or not notice.stat().st_size:
                raise data_backup.BackupError("설치본에서 백업 도구의 라이선스 고지를 찾지 못했습니다.")
        else:
            restic = args.restic
        if not restic.is_absolute() or not restic.is_file():
            raise data_backup.BackupError("백업 도구의 실행 파일을 확인하세요.")
        if not args.data.is_absolute() or not args.data.is_dir():
            raise data_backup.BackupError("읽을 자료 폴더의 절대 경로를 지정하세요.")
        data = args.data.resolve()
        key = getpass.getpass("복구 키: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\r\n")
        if not key.strip():
            raise data_backup.BackupError("복구 키를 입력하세요.")
        if args.action == "register":
            if not args.destination.is_absolute():
                raise data_backup.BackupError("백업 폴더의 절대 경로를 지정하세요.")
            data_backup.register_daily(data, args.destination.resolve(), args.repository_id, args.daily_at,
                                       key=key, restic=str(restic))
            result = {"outcome": "registered"}
        elif args.action == "run":
            result = data_backup.run_due(data, key=key, restic=str(restic))
        else:
            if not args.target.is_absolute():
                raise data_backup.BackupError("복원할 빈 폴더의 절대 경로를 지정하세요.")
            data_backup.verify_daily(data, args.target, args.snapshot, key=key, restic=str(restic))
            result = {"outcome": "restored"}
    except data_backup.BackupError as exc:
        print(exc, file=sys.stderr)
        return 1
    except LocalDataBusy:
        print("다른 작업이 자료 폴더를 사용 중입니다. 작업이 끝난 뒤 다시 시도하세요.", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        print("백업 작업을 끝내지 못했습니다. 설정과 폴더 상태를 확인하세요.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(json.dumps(result))
    return 2 if result["outcome"] == "deferred" else 0


def _reset_data_folder():
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise ValueError("--data로 자료 폴더를 지정하세요.")
    profile = Path(base) / "RealMinute" / "Desktop"
    config = profile / "config" / "install-mode.json"
    if not config.exists():
        return profile / "meetings"
    unreadable = ValueError("앱의 저장 위치 설정을 읽지 못했습니다. --data로 자료 폴더를 지정하세요.")
    try:
        saved = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise unreadable from exc
    folder = saved.get("data_dir") if isinstance(saved, dict) and saved.get("schema") == 1 else ""
    if folder is None:
        return profile / "meetings"
    if not isinstance(folder, str) or not Path(folder.strip()).is_absolute():
        raise unreadable
    return Path(folder.strip())


def reset_password_main(argv):
    from realminute import solo_accounts, teamserver
    from realminute.fileio import LocalDataBusy, local_data_lock

    parser = argparse.ArgumentParser(prog="local_server.py")
    parser.add_argument("--data", type=Path)
    parser.add_argument("--reset-password", metavar="EMAIL", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        data = (args.data or _reset_data_folder()).resolve()
        settings = solo_accounts.settings_for(data, developer=False)
        if not (settings["auth_dir"] / "accounts.sqlite").is_file():
            raise ValueError(f"이 자료 폴더에는 계정이 없습니다: {data}")
        with local_data_lock(data):
            password = teamserver._prompt("새 비밀번호 (12자 이상): ", secret=True)
            if password != teamserver._prompt("비밀번호 확인: ", secret=True):
                raise ValueError("두 비밀번호가 다릅니다. 다시 실행하세요.")
            store = teamserver._make_store(settings)
            try:
                store.reset_password_cli(args.reset_password, password)
            finally:
                store.close()
    except LocalDataBusy:
        print("RealMinute를 완전히 끈 뒤 다시 실행하세요.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("비밀번호를 바꾸지 못했습니다. 자료 폴더의 상태를 확인하세요.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print("비밀번호를 바꿨습니다. RealMinute를 열어 새 비밀번호로 로그인하세요.")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--shared-pc", action="store_true")
    parser.add_argument("--init", metavar="USER")
    parser.add_argument("--model", type=Path)
    parser.add_argument("--dist", type=Path, default=ROOT / "apps/web/dist")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-phone-qr", action="store_true")
    parser.add_argument("--device-listener", nargs=5, metavar=("IP", "PORT", "HOST", "CERT", "KEY"))
    args = parser.parse_args()
    device_endpoint = None
    if args.device_listener:
        import ipaddress
        bind, port, device_host, cert, key = args.device_listener
        try:
            address = ipaddress.IPv4Address(bind)
            port = int(port)
            if (not args.desktop or address.is_unspecified or address.is_multicast
                    or not 0 <= port <= 65535 or not re.fullmatch(r"[a-zA-Z0-9.-]+", device_host)):
                raise ValueError
            from realminute.phone_tls import cert_pin_from_pem, disable_tls_resumption
            tls = disable_tls_resumption(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
            tls.load_cert_chain(cert, key)
            leaf_cert_pin = cert_pin_from_pem(cert)
        except (OSError, ValueError):
            parser.error("기기 연결에는 이 컴퓨터의 IP, 포트, 서버 이름과 TLS 인증서가 필요합니다.")
        device_endpoint = (bind, port, device_host, tls, leaf_cert_pin)
    os.umask(0o077)
    args.data = args.data.resolve()
    args.dist = args.dist.resolve()
    args.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt" and (args.data.stat().st_mode & 0o077 or args.data.stat().st_uid != os.getuid()):
        parser.error("본인만 접근할 수 있는 전용 폴더를 지정하세요.")
    tool_path = os.environ.get("REALMINUTE_TOOL_PATH") or os.environ.get("PATH", "")
    args.tool_env = {**os.environ, "PATH": tool_path}
    args.tool_env.pop("REALMINUTE_TOOL_PATH", None)
    args.developer = os.environ.get("REALMINUTE_DEVELOPER") == "1"
    for key in tuple(os.environ):
        if key not in {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "SYSTEMROOT", "USERPROFILE", "LOCALAPPDATA", "TEMP", "TMP", "PATHEXT", "REALMINUTE_RESTIC"}:
            del os.environ[key]
    os.environ.update(MINUTES_PRETRANSCRIBE="0", XDG_DATA_HOME=str(args.data))
    from realminute.fileio import atomic_write_text, local_data_lock
    with local_data_lock(args.data) as args.data_guard:
        path = args.data / "account.json"
        if args.init:
            if path.exists() or (args.data / "recordings").exists() or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", args.init):
                parser.error("새 저장 폴더와 영문 또는 숫자 계정명을 지정하세요.")
            password = getpass.getpass("새 비밀번호 (12자 이상) ")
            if len(password) < 12 or password != getpass.getpass("비밀번호 확인 "):
                parser.error("비밀번호 길이와 입력값을 확인하세요.")
            salt = secrets.token_hex(16)
            atomic_write_text(path, json.dumps(dict(user=args.init, salt=salt, hash=digest(password, salt))))
            return
        if (not args.desktop and not path.is_file()) or not args.model or not args.model.is_file() or not all(
                (args.dist / name).is_file() and (args.dist / name).stat().st_size
                for name in REQUIRED_WEB_ASSETS):
            parser.error("계정 초기화와 모델 파일, 웹 빌드를 확인하세요.")
        for binary in ("ffmpeg", "ffprobe", "whisper-cli"):
            if not shutil.which(binary):
                parser.error(f"{binary} 실행 파일이 필요합니다.")
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        if args.desktop:
            if path.exists():
                parser.error("앱 전용 저장 폴더를 사용하세요.")
            secret = sys.stdin.buffer.readline(100).strip().decode("ascii")
            if not re.fullmatch("[0-9a-f]{64}", secret):
                parser.error("앱을 다시 시작하세요.")
            # A Windows child that inherits a pipe its parent is blocked reading never finishes starting.
            app_pipe = os.fdopen(os.dup(0))
            with open(os.devnull) as nothing:
                os.dup2(nothing.fileno(), 0)
            sys.stdin = app_pipe
            salt = secrets.token_hex(16)
            serve(args, dict(user="owner", salt=salt, hash=digest(secret, salt)), desktop=True,
                  device_endpoint=device_endpoint)
        else:
            serve(args, json.loads(path.read_text()))


if __name__ == "__main__":
    if sys.argv[1:2] == ["backup"]:
        sys.exit(backup_main(sys.argv[2:]))
    if any(arg.split("=", 1)[0] == "--reset-password" for arg in sys.argv[1:]):
        sys.exit(reset_password_main(sys.argv[1:]))
    main()
