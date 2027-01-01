from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import threading
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs

from . import data_backup, secret_store, web
from .data_backup import BackupError
from .failure_cause import public_error
from .fileio import LocalDataBusy, atomic_write_secret

_LOG = logging.getLogger(__name__)
CREDENTIAL_TARGET = "RealMinute/desktop/backup"
PATH = "/api/backup"
_TICK_SEC = 60.0
_RETRY_SEC = 3600.0


class _FileKey:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> str | None:
        try:
            return self.path.read_text(encoding="utf-8") or None
        except FileNotFoundError:
            return None

    def write(self, key: str) -> None:
        atomic_write_secret(self.path, key)
        os.chmod(self.path, 0o600)


def key_store(data: Path):
    if os.name == "nt":
        return secret_store.WindowsCredentialStore(CREDENTIAL_TARGET)
    return _FileKey(data / data_backup.KEY_FILE)


class WriteGate:

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writers = 0
        self._paused = False

    @contextmanager
    def write(self):
        with self._lock:
            allowed = not self._paused
            self._writers += allowed
        try:
            yield allowed
        finally:
            with self._lock:
                self._writers -= allowed

    @contextmanager
    def pause(self):
        with self._lock:
            if self._paused or self._writers:
                raise BackupError("저장 중인 작업이 있습니다. 잠시 뒤 다시 시도하세요.")
            self._paused = True
        try:
            yield
        finally:
            with self._lock:
                self._paused = False


class BackupService:
    def __init__(self, data: Path, *, restic: str | None, backend, guard: int | None = None, keys=None) -> None:
        self.data = data.resolve()
        self.restic = restic
        self.backend = backend
        self.guard = guard
        self.keys = keys or key_store(self.data)
        self.gate = WriteGate()
        self._one = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def state(self) -> dict:
        state = data_backup.status(self.data)
        return {
            "available": bool(self.restic),
            "source": str(self.data),
            "configured": bool(state.get("daily_scope")),
            "dest": state.get("dest") or "",
            "daily_at": state.get("daily_at") or "",
            "last_success": state.get("last_success"),
            "last_error": state.get("last_error"),
            "pending_delete": state.get("purge_pending") or "",
        }

    def _secret(self) -> tuple[str, str]:
        if not self.restic:
            raise BackupError("백업 도구(restic)를 찾지 못했습니다. 설치 상태를 확인하세요.")
        key = self.keys.read()
        if not key:
            raise BackupError("복구 키를 다시 입력해 저장하세요.")
        return key, self.restic

    @contextmanager
    def _operation(self):
        if not self._one.acquire(blocking=False):
            raise BackupError("다른 백업 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.")
        try:
            yield
        finally:
            self._one.release()

    @contextmanager
    def _still(self):
        from .solo_accounts import active_work_reason
        with self.gate.pause():
            busy = active_work_reason(self.backend())
            if busy:
                raise BackupError(busy)
            yield

    def setup(self, dest: str, daily_at: str, key: str) -> None:
        if not self.restic:
            self._secret()
        folder = Path(dest)
        if not dest.strip() or not folder.is_absolute():
            raise BackupError("백업 폴더의 전체 경로를 입력하세요.")
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_at):
            raise BackupError("백업 시각을 시:분 형식으로 지정하세요.")
        key = key if key.strip() else self.keys.read() or ""
        if not key:
            raise BackupError("복구 키를 입력하세요.")
        with self._operation():
            state = data_backup.status(self.data)
            folder = folder.resolve()
            if state.get("daily_scope") and state.get("dest") != str(folder):
                raise BackupError("이미 정한 백업 폴더는 이 화면에서 바꿀 수 없습니다.")
            if not state.get("daily_scope"):
                data_backup.configure(self.data, folder, key=key, restic=self.restic)
            found = state.get("repository_id") or data_backup.repository_id(folder, key=key, restic=self.restic)
            data_backup.register_daily(self.data, folder, found, daily_at, key=key, restic=self.restic,
                                       guard=self.guard)
            self.keys.write(key)

    def run(self, now: datetime.datetime | None = None) -> str:
        key, restic = self._secret()
        with self._operation(), self._still():
            try:
                return data_backup.run_due(self.data, key=key, restic=restic, now=now, guard=self.guard)["outcome"]
            except LocalDataBusy:
                return "deferred"

    def snapshots(self) -> list[dict]:
        key, restic = self._secret()
        with self._operation():
            return data_backup.completed_snapshots(self.data, key=key, restic=restic, guard=self.guard)

    def restore(self, snapshot: str, target: str) -> None:
        key, restic = self._secret()
        if not Path(target).is_absolute():
            raise BackupError("복원할 빈 폴더의 전체 경로를 입력하세요.")
        with self._operation():
            if data_backup.status(self.data).get("purge_pending"):
                raise BackupError("끝나지 않은 완전 삭제가 있습니다. 먼저 끝내세요.")
            data_backup.verify_daily(self.data, Path(target), snapshot, key=key, restic=restic, guard=self.guard)

    def removed_meetings(self) -> dict[str, str]:
        key, restic = self._secret()
        with self._operation():
            return data_backup.backed_up_meetings(self.data, key=key, restic=restic)

    def _require_repository(self, key: str, restic: str, *, retry: bool) -> None:
        data_backup.completed_snapshots(self.data, key=key, restic=restic, guard=self.guard, copies_ok=retry)

    def purge(self, meeting_id: str) -> None:
        """Delete a meeting from the trash and from every backup. Calling again finishes an interrupted delete."""
        key, restic = self._secret()
        if not data_backup._is_meeting_id(meeting_id):
            raise BackupError("지울 회의를 확인하세요.")
        with self._operation(), self._still():
            state = data_backup.status(self.data)
            pending = state.get("purge_pending")
            if pending and pending != meeting_id:
                raise BackupError("끝나지 않은 완전 삭제가 있습니다. 먼저 끝내세요.")
            backend = self.backend()
            sessions = list(backend.backup_manager.sessions.values())
            spares = [s for s in sessions if s.backup_of == meeting_id]
            if (backend.session_manager.get_session(meeting_id) or any(s.session_id == meeting_id for s in sessions)
                    or (spares and (backend.recordings_dir / meeting_id).exists())):
                raise BackupError("자료에 남아 있는 회의는 지울 수 없습니다. 먼저 휴지통으로 옮기세요.")
            if any(s.status in ("recording", "preparing") for s in spares):
                raise BackupError("예비 녹음이 끝나지 않아 지울 수 없습니다. 예비 녹음을 끝내거나 취소한 뒤 다시 시도하세요.")
            self._require_repository(key, restic, retry=bool(pending))
            for spare in spares:
                if not backend.backup_manager.delete_session(spare.session_id).get("ok"):
                    raise BackupError("예비 녹음을 지우지 못했습니다. 잠시 뒤 다시 시도하세요.")
            data_backup._save(self.data, {**data_backup.status(self.data), "purge_pending": meeting_id})
            backend.purge_trashed({meeting_id})
            data_backup.purge(self.data, meeting_id, key=key, restic=restic)
            done = data_backup.status(self.data)
            done.pop("purge_pending", None)
            data_backup._save(self.data, done)

    def tick(self, now: datetime.datetime) -> bool:
        """Run the daily backup if one is owed. False when it should not be tried again soon."""
        state = data_backup.status(self.data)
        if not state.get("daily_scope") or not self.restic:
            return True
        if (state.get("last_round") or "") >= data_backup.due_day(state["daily_at"], now):
            return True
        try:
            return self.run(now) != "deferred"
        except (BackupError, OSError, ValueError):
            _LOG.warning("daily backup did not finish", exc_info=True)
            return False

    def start(self) -> None:
        def loop():
            wait = _TICK_SEC
            while not self._stop.wait(wait):
                wait = _TICK_SEC if self.tick(datetime.datetime.now()) else _RETRY_SEC

        self._thread = threading.Thread(target=loop, daemon=True, name="daily-backup")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=10.0)


def find_restic(environ=os.environ) -> str | None:
    found = environ.get("REALMINUTE_RESTIC") or shutil.which("restic")
    return str(Path(found).resolve()) if found and Path(found).is_file() else None


def for_team_server(backend) -> BackupService | None:
    recordings = Path(backend().recordings_dir).resolve()
    if recordings.name != "recordings":
        return None
    return BackupService(recordings.parent, restic=find_restic(), backend=backend)


def _meeting_rows(handler, service: BackupService) -> list[dict]:
    backend = service.backend()
    trashed = backend.session_manager.list_trash()
    visible = {row["session_id"]: row.get("title") for row in
               handler._meet_visible_rows(backend, list(trashed), trashed=True)}
    rows = {row["session_id"]: {"id": row["session_id"], "title": visible.get(row["session_id"]) or "",
                                "deleted_at": row.get("deleted_at"), "in_trash": True} for row in trashed}
    if service.state()["configured"]:
        for meeting_id, title in service.removed_meetings().items():
            rows.setdefault(meeting_id, {"id": meeting_id, "title": "" if web._ACCESS else title,
                                         "deleted_at": None, "in_trash": False})
    return list(rows.values())


def handle(handler, parsed) -> bool:
    """Serve `/api/backup` for a signed-in request. Returns True when the request was handled."""
    service = web.backup_service()
    if parsed.path != PATH:
        return False
    if service is None:
        handler._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "이 설치에서는 백업을 쓸 수 없습니다."})
        return True
    if not handler._meet_may_back_up():
        handler._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "백업은 관리자만 다룰 수 있습니다."})
        return True
    if handler.command == "POST" and not handler._meet_write_allowed():
        handler._meet_reject_csrf()
        return True
    try:
        if handler.command == "POST":
            handler._write_json(HTTPStatus.OK, {"ok": True, **_act(service, handler._meet_read_json())})
            return True
        view = parse_qs(parsed.query).get("view", [""])[0]
        if view == "snapshots":
            reply = {"snapshots": service.snapshots()}
        elif view == "meetings":
            reply = {"meetings": _meeting_rows(handler, service)}
        else:
            reply = {"status": service.state()}
        handler._write_json(HTTPStatus.OK, {"ok": True, **reply})
    except BackupError as exc:
        handler._write_json(HTTPStatus.CONFLICT, {"ok": False, "error": public_error(exc), "status": service.state()})
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        _LOG.warning("backup request failed", exc_info=True)
        handler._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
            "ok": False, "error": "백업 작업을 끝내지 못했습니다. 설정과 폴더 상태를 확인하세요."})
    return True


def _act(service: BackupService, body) -> dict:
    body = body if isinstance(body, dict) else {}

    def text(name: str) -> str:
        value = body.get(name)
        return value if isinstance(value, str) else ""

    action = body.get("action")
    outcome = "done"
    if action == "setup":
        service.setup(text("dest"), text("daily_at"), text("key"))
    elif action == "run":
        outcome = service.run()
    elif action == "restore":
        service.restore(text("snapshot"), text("target"))
    elif action == "purge":
        if not text("meeting_id") or text("confirm") != text("meeting_id"):
            raise BackupError("완전 삭제를 확인한 뒤 다시 시도하세요.")
        service.purge(text("meeting_id"))
    else:
        raise BackupError("지원하지 않는 요청입니다.")
    return {"outcome": outcome, "status": service.state()}
