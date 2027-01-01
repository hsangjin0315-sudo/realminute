"""The meaning index of one connected folder and the llama-server that builds it.

The app process is the only writer of the index. A connector only reads it and `endpoint.json`.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import secrets
import shutil
import signal
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from . import reference_consent, source_model
from .ai import send
from .fileio import atomic_write_text

if TYPE_CHECKING:
    from realminute_connect.selected_folder import SelectedFolder

log = logging.getLogger(__name__)

DIR_NAME = "source_search"
MODEL_NAME = "Qwen3-Embedding-0.6B-Q8_0.gguf"
LLAMA_ENV = "REALMINUTE_LLAMA_SERVER"
ROUND_SECONDS = 60
MAX_FAILURES = 3
RETRY_SECONDS = 3600
START_SECONDS = 180
HEALTH_SECONDS = 10
_BOOTSTRAP = ("import sys; sys.path.append(sys.argv.pop(1)); "
              "from realminute_connect.server import main; sys.exit(main())")


def next_step(*, connected: bool, semantic: bool, installed: bool, alive: bool, resting: bool, busy: bool) -> str:
    """What one round does: off, missing_model, launch, failed, paused or index."""
    if not connected or not semantic:
        return "off"
    if not installed:
        return "missing_model"
    if not alive:
        return "failed" if resting else "launch"
    return "paused" if busy else "index"


def find_llama(environ=os.environ) -> Optional[Path]:
    found = environ.get(LLAMA_ENV) or shutil.which("llama-server")
    return Path(found).resolve() if found and Path(found).is_file() else None


_has_argument = send.process_has_argument


def find_kordoc(environ=os.environ) -> Optional[str | tuple[str, str]]:
    from realminute_connect.convert import Refused, kordoc_command

    root = Path(__file__).resolve().parents[3]
    node, cli = root / "bin/node.exe", root / "bin/kordoc/dist/cli.js"
    if node.is_file() and cli.is_file():
        return (str(node), str(cli))
    found = environ.get("KORDOC_BIN") or shutil.which("kordoc")
    if not found:
        return None
    try:
        kordoc_command(found)
    except Refused:
        return None
    return found


def reap(folder: Path) -> None:
    endpoint = Path(folder) / "endpoint.json"
    try:
        try:
            saved = json.loads(endpoint.read_text(encoding="utf-8"))
            pid, mark = int(saved["pid"]), str(saved["mark"])
        except (ValueError, KeyError, TypeError):
            pid, mark = 0, ""
        if pid > 1 and mark and _has_argument(pid, mark):
            os.kill(pid, signal.SIGKILL)
        endpoint.unlink(missing_ok=True)
    except FileNotFoundError:
        return
    except (OSError, send.ProcessError) as exc:
        log.warning("an old search server could not be checked or ended: %s", type(exc).__name__)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        if _redirected(path):
            os.rmdir(path)  # a Windows junction
        else:
            shutil.rmtree(path)


def _redirected(path: Path) -> bool:
    expected = os.path.join(os.path.realpath(path.parent), path.name)
    return os.path.normcase(os.path.realpath(path)) != os.path.normcase(expected)


class SourceIndex:
    def __init__(self, data: Path, backend: Callable, *, server_exe: Optional[Path], model: Optional[Path] = None,
                 per_person: Callable[[], bool] = lambda: False):
        self.data = Path(data).resolve()
        self.folder = self.data / DIR_NAME
        self.backend = backend
        self.server_exe = server_exe
        self.model = model or self.folder / "model" / MODEL_NAME
        self.per_person = per_person
        self._round_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._server_lock = threading.Lock()
        self._stop = threading.Event()
        self._interrupt = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[send.ServerProcess] = None
        self._kill: Callable[[], None] = lambda: None
        self._url = ""
        self._failures = 0
        self._retry_at = 0.0
        self._state = "off"
        self._total = 0
        self._clear_counts()
        self._download_done = 0
        self._download_total = 0

    def _clear_counts(self) -> None:
        self._documents = 0
        self._unread = 0
        self._partial = False

    def start(self) -> None:
        reap(self.folder)
        reference_consent.use_folder_search(self.search_command)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="source-index")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._interrupt.set()
        self._wake.set()
        reference_consent.use_folder_search(None)
        self._kill_server()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._kill_server()

    def status(self) -> dict:
        settings = self._settings()
        if settings is None:
            return {"state": "off", "folder": "", "semantic": False}
        state = self.state()
        if not self._selected(settings).available():
            state = {"state": "unreachable"}
        elif state["state"] in ("off", "unreachable"):
            state = {"state": "reading"}
        elif not settings["semantic"] and state["state"] in ("missing_model", "failed", "indexing", "downloading"):
            state = {"state": "ready"}
        return {**state, "folder": settings["folder"], "semantic": settings["semantic"],
                "documents": self._documents, "unread": self._unread,
                "partial": self._partial, "converter": find_kordoc() is not None}

    def state(self) -> dict:
        if self._state == "downloading":
            return {"state": "downloading", "done": self._download_done, "total": self._download_total}
        if self._state != "indexing":
            return {"state": self._state}
        done = 0
        try:
            uri = (self.folder / "index" / "index.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                done = db.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        except sqlite3.Error:
            pass
        return {"state": "indexing", "done": min(done, self._total), "total": self._total}

    def connect(self, folder: Path, *, semantic: bool = True) -> None:
        from realminute_connect.convert import Refused, _within
        from realminute_connect.selected_folder import folder_marker

        source = Path(folder)
        try:
            marker = folder_marker(source)
        except OSError as exc:
            raise Refused("이 폴더를 안전하게 열 수 없습니다. 링크가 아닌 읽을 수 있는 로컬 폴더를 골라 주세요.") from exc
        if any(_within(source, path) or _within(path, source) for path in self._app_data()):
            raise Refused("앱 저장 폴더나 그 안의 폴더는 연결할 수 없습니다. 다른 폴더를 골라 주세요.")
        with self._settings_lock:
            if self.per_person():
                raise Refused("로그인 계정을 쓰는 동안에는 자료 폴더를 연결할 수 없습니다.")
            self._disconnect()
            self._save_settings({"folder": str(source), "semantic": semantic, "marker": marker,
                                 "selection": secrets.token_hex(16)})

    def set_semantic(self, semantic: bool) -> None:
        with self._settings_lock:
            settings = self._settings()
            if settings is not None:
                self._state = "reading"
                self._save_settings({**settings, "semantic": semantic})

    def disconnect(self) -> None:
        with self._settings_lock:
            self._disconnect()

    def _disconnect(self) -> None:
        from realminute_connect.selected_folder import clear_conversions

        self._interrupt.set()
        self._kill_server()
        try:
            with self._round_lock:
                self._kill_server()
                if not os.path.lexists(self.folder):
                    return
                if _redirected(self.folder):
                    raise OSError("the search folder is a link")
                _remove(self.folder / "source.json")
                clear_conversions(self.folder)
                _remove(self.folder / "index")
                self._state = "off"
                self._clear_counts()
        finally:
            if not self._stop.is_set():
                self._interrupt.clear()

    def search_command(self) -> str:
        """The connector command for the connected folder, as the JSON list a ticket takes."""
        settings = self._settings()
        spec = importlib.util.find_spec("realminute_connect")
        if self.per_person() or settings is None or spec is None or not spec.origin:
            return ""
        package = Path(spec.origin).resolve().parent
        if not (package / "server.py").is_file():
            return ""
        selected = self._selected(settings)
        command = [sys.executable, "-I", "-c", _BOOTSTRAP, str(package.parent),
                   "markdown", str(selected.root), "--read-only",
                   "--selected-folder", str(selected.settings), selected.selection]
        if settings["semantic"]:
            command += ["--index", str(self.folder)]
        return json.dumps(command)

    def _app_data(self) -> list[Path]:
        recordings = Path(self.backend().recordings_dir).resolve()
        return [path for path in (self.data, recordings) if path.is_dir()]

    def _selected(self, settings: dict) -> SelectedFolder:
        from realminute_connect.selected_folder import SelectedFolder

        return SelectedFolder(Path(settings["folder"]), self.folder / "source.json", settings.get("selection") or "-")

    def _save_settings(self, settings: dict) -> None:
        atomic_write_text(self.folder / "source.json", json.dumps(settings, ensure_ascii=False), refuse_symlink=True)
        self._failures, self._retry_at = 0, 0.0
        self._wake.set()

    def _settings(self) -> Optional[dict]:
        try:
            saved = json.loads((self.folder / "source.json").read_text(encoding="utf-8"))
            if not isinstance(saved["folder"], str) or not Path(saved["folder"]).is_absolute():
                return None
            selection = saved.get("selection")
            return {"folder": saved["folder"], "semantic": bool(saved["semantic"]), "marker": saved.get("marker"),
                    "selection": selection if isinstance(selection, str) and selection else None}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def import_model(self, path: str | Path) -> dict:
        with self._round_lock:
            source_model.import_file(path, self.model.parent, source_model.expected_hash())
            self._state = "ready"
            self._download_done = self._download_total = 0
            self._failures, self._retry_at = 0, 0.0
            self._wake.set()
            return self.status()

    def _prepare_model(self) -> str:
        try:
            if source_model.matches(self.model, source_model.expected_hash()):
                return "ready"
            spec = source_model.source()
        except OSError:
            spec = None
        self._kill_server()
        if spec is None:
            self._download_done = self._download_total = 0
            return "missing_model"
        self._state = "downloading"
        url, expected = spec
        try:
            result = source_model.download(
                self.model.parent, url, expected,
                stop=lambda: self._interrupt.is_set() or self._stop.is_set())
        except (source_model.Refused, OSError):
            log.warning("the search model could not be downloaded")
            self._download_done = self._download_total = 0
            return "missing_model"
        if result["state"] == "ready":
            self._download_done = self._download_total = 0
            self._failures, self._retry_at = 0, 0.0
            return "ready"
        self._download_done, self._download_total = result["done"], result["total"]
        return result["state"]

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.round()
            except Exception as exc:
                log.warning("search index round failed: %s", type(exc).__name__)
            self._wake.wait(ROUND_SECONDS)

    def round(self) -> None:
        if self.per_person():
            self.disconnect()
            return
        with self._round_lock:
            if self._interrupt.is_set():
                return
            settings = self._settings()
            if self._alive() and not self._healthy():
                self._kill_server()
            if settings is None:
                self._kill_server()
                self._state = "off"
                return
            selected = self._selected(settings)
            if not self._sync(selected):
                return
            if settings["semantic"]:
                outcome = self._prepare_model()
                if outcome != "ready":
                    self._state = outcome
                    return
            step = self._step(settings)
            if step == "launch":
                if not self._launch():
                    return self._failed()
                step = self._step(settings)
            self._state = "indexing" if step == "index" else "ready" if step == "off" else step
            if step in ("off", "missing_model"):
                self._kill_server()
            if step == "index":
                self._index(selected)

    def _sync(self, selected: SelectedFolder) -> bool:
        from realminute_connect.convert import hangul_renderer
        from realminute_connect.selected_folder import SourceUnreachable, clear_conversions

        from .solo_accounts import active_work_reason

        self._state = "reading"
        kordoc = find_kordoc()
        render = hangul_renderer(kordoc, self._interrupt) if kordoc else None
        documents = unread = 0
        try:
            for path in selected.markdown_paths():
                if self._interrupt.is_set():
                    return False
                documents += 1
                if path.suffix.lower() == ".md":
                    continue
                if active_work_reason(self.backend()):
                    self._state = "paused"
                    return False
                try:
                    selected.read_markdown(path, render=render)
                except SourceUnreachable:
                    raise
                except (OSError, ValueError):
                    unread += 1
            if not selected.available():
                raise SourceUnreachable()
        except SourceUnreachable:
            self._kill_server()
            self._state = "unreachable"
            self._clear_counts()
            clear_conversions(self.folder)
            return False
        self._documents, self._unread, self._partial = documents, unread, selected.partial
        return not self._interrupt.is_set()

    def _step(self, settings: Optional[dict]) -> str:
        from .solo_accounts import active_work_reason

        semantic = bool(settings and settings["semantic"])
        return next_step(
            connected=settings is not None, semantic=semantic,
            installed=bool(semantic and self.server_exe and self.server_exe.is_file() and self.model.is_file()),
            alive=self._alive(), resting=time.monotonic() < self._retry_at,
            busy=bool(active_work_reason(self.backend())))

    def _index(self, selected: SelectedFolder) -> None:
        from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
        from realminute_connect.selected_folder import SourceUnreachable
        from realminute_connect.semantic import LlamaServer, SemanticIndex, Unavailable, read_endpoint

        from .solo_accounts import active_work_reason

        def should_stop() -> bool:
            return self._interrupt.is_set() or bool(active_work_reason(self.backend()))

        try:
            adapter = MarkdownFolderAdapter(selected.root, selection=selected, semantic=SemanticIndex(
                self.folder / "index", LlamaServer(lambda: read_endpoint(self.folder))))
            done = adapter.update_index(should_stop, on_documents=self._set_total)
        except SourceUnreachable:
            self._state = "unreachable"
            return
        except (Unavailable, OSError, ValueError):
            if not self._interrupt.is_set():
                self._kill_server()
                self._failed()
            return
        self._failures = 0
        self._state = "paused" if done["stopped"] else "ready"

    def _set_total(self, documents: int) -> None:
        self._total = documents

    def _failed(self) -> None:
        if self._interrupt.is_set():
            return
        self._failures += 1
        self._state = "failed"
        log.warning("the search model server or its index failed")
        if self._failures >= MAX_FAILURES:
            self._failures, self._retry_at = 0, time.monotonic() + RETRY_SECONDS

    def _alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _healthy(self) -> bool:
        try:
            return send.local_status(self._url + "/health", HEALTH_SECONDS) == 200
        except OSError:
            return False

    def _launch(self) -> bool:
        self._kill_server()
        key, mark = secrets.token_urlsafe(32), f"realminute-{secrets.token_hex(16)}"
        with self._server_lock:
            if self._interrupt.is_set():
                return False
            proc, self._kill, self._url = send.start_llama_server(self.server_exe, self.model, key=key, mark=mark)
            self._proc = proc
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_text(self.folder / "endpoint.json",
                              json.dumps({"url": self._url, "key": key, "pid": proc.pid, "mark": mark}),
                              refuse_symlink=True)
            os.chmod(self.folder / "endpoint.json", 0o600)
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline and proc.poll() is None and not self._interrupt.is_set():
            if self._healthy():
                return True
            self._interrupt.wait(0.2)
        self._kill_server()
        return False

    def _kill_server(self) -> None:
        with self._server_lock:
            proc, self._proc = self._proc, None
            if proc is None:
                return
            if proc.poll() is None or os.name == "nt":
                self._kill()
            try:
                proc.wait(timeout=10)
            except send.ProcessError:
                log.warning("the search model server did not stop")
            try:
                (self.folder / "endpoint.json").unlink(missing_ok=True)
            except OSError:
                log.warning("the search endpoint file could not be removed")


def start(data: Path, backend: Callable, *, server_exe: Optional[Path],
          per_person: Callable[[], bool]) -> Optional[SourceIndex]:
    """None where people have their own permissions: the folder is not filtered per viewer yet."""
    reap(Path(data).resolve() / DIR_NAME)
    if per_person():
        return None
    index = SourceIndex(data, backend, server_exe=server_exe, per_person=per_person)
    index.start()
    return index
