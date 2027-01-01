from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Event
from typing import Callable, Literal

import yaml

EXTENSIONS = (".hwp", ".hwpx", ".pdf", ".docx", ".md")
NO_CONVERTER = "문서를 읽는 도구가 없습니다"
RECORD_NAME = ".source-copy.json"
MEETING_MARK = "metadata.json"
TIMEOUT_SECONDS = 300
APP_DATA_ENV = ("REALMINUTE_DATA_DIR", "MINUTES_RECORDINGS_DIR")
NOTICE = ("안내: 연결한 폴더의 문서는 전체 열람 공통 자료가 됩니다. "
          "모두에게 보여도 되는 폴더만 연결해 주세요.")


class Refused(ValueError):
    safe_to_show = True


def _within(path: Path, folder: Path) -> bool:
    for item in (path, *path.parents):
        try:
            if os.path.samefile(item, folder):
                return True
        except OSError:
            continue
    return False


def _is_meeting_folder(folder: Path) -> bool:
    return os.path.exists(folder / MEETING_MARK)


def check_folders(source: Path, copy: Path, app_data: list[Path]) -> None:
    if not source.is_dir():
        raise Refused("원본 폴더를 열 수 없습니다. 사본은 그대로 두었습니다.")
    if any(_is_meeting_folder(folder) for folder in (source, *source.parents)):
        raise Refused(f"원본 폴더가 회의 폴더({MEETING_MARK} 이 있는 폴더)이거나 그 안에 있습니다. 다른 폴더를 골라 주세요.")
    if _within(copy, source) or _within(source, copy):
        raise Refused("사본 폴더는 원본 폴더와 달라야 하고, 서로 안에 있으면 안 됩니다.")
    if not app_data:
        raise Refused("앱 저장 폴더를 알 수 없습니다. --app-data 로 알려 주세요.")
    for data in app_data:
        if not data.is_dir():
            raise Refused(f"앱 저장 폴더가 없습니다: {data}")
        if _within(data, source) or _within(source, data):
            raise Refused("원본 폴더가 앱 저장 폴더를 포함하거나 그 안에 있습니다. 다른 폴더를 골라 주세요.")
    if not any(_within(copy, data) and not _within(data, copy) for data in app_data):
        raise Refused("사본 폴더는 앱 저장 폴더 안에 두어야 합니다.")


def _scan(source: Path) -> tuple[list[str], bool, int]:
    found: list[str] = []
    meetings = 0
    errors: list[OSError] = []
    for folder, dirs, files in os.walk(source, onerror=errors.append):
        keep = []
        for name in sorted(dirs):
            path = Path(folder) / name
            # resolve() also catches Windows junctions, which os.walk would follow.
            if not name.startswith(".") and not path.is_symlink() and path.resolve().is_relative_to(source):
                if _is_meeting_folder(path):
                    meetings += 1
                else:
                    keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = Path(folder) / name
            if name.startswith((".", "~$")) or path.suffix.lower() not in EXTENSIONS:
                continue
            try:
                mode = path.lstat().st_mode
            except OSError as exc:
                errors.append(exc)
                continue
            if stat.S_ISREG(mode):
                found.append(path.relative_to(source).as_posix())
    return found, not errors, meetings


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_markdown(name: str) -> bool:
    return name.lower().endswith(".md")


def _target(copy: Path, rel: str) -> Path | None:
    parts = rel.split("/")
    if any(part in ("", ".", "..") or "\\" in part or ":" in part and os.name == "nt" for part in parts):
        return None
    path = copy
    for part in parts[:-1]:
        path = path / part
        if path.is_symlink() or (path.exists() and not path.resolve().is_relative_to(copy)):
            return None
    return path / (parts[-1] if _is_markdown(parts[-1]) else f"{parts[-1]}.md")


def _state(path: Path, entry: dict) -> Literal["ours", "other", "missing"]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    if stat.S_ISREG(info.st_mode) and _digest(path.read_bytes()) in (entry.get("sha"), entry.get("old_sha")):
        return "ours"
    return "other"


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".convert.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _load_record(copy: Path, source: Path) -> dict:
    path = copy / RECORD_NAME
    if not os.path.lexists(path):
        if copy.is_dir() and any(item.name != ".lock" for item in copy.iterdir()):
            raise Refused("사본 폴더가 비어 있지 않고, 변환 명령이 만든 폴더도 아닙니다. 새 폴더를 지정해 주세요.")
        return {"source": str(source), "files": {}}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        saved, files = record["source"], record["files"]
        if not isinstance(files, dict) or not all(isinstance(v, dict) for v in files.values()):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused("사본 폴더의 기록 파일을 읽을 수 없습니다. 새 폴더를 지정해 주세요.") from None
    if saved != str(source):
        raise Refused("이 사본 폴더는 다른 원본 폴더의 것입니다. 새 폴더를 지정해 주세요.")
    return record


def _save_record(copy: Path, record: dict) -> None:
    _write(copy / RECORD_NAME, json.dumps(record, ensure_ascii=False).encode("utf-8"))


@contextmanager
def _lock(copy: Path):
    copy.mkdir(parents=True, exist_ok=True)
    with open(copy / ".lock", "a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("같은 사본 폴더를 변환하는 중입니다. 끝난 뒤 다시 실행해 주세요.") from None
        yield


def kordoc_command(path: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if isinstance(path, (list, tuple)):
        command = [str(item) for item in path]
        if len(command) != 2 or not all(Path(item).is_file() for item in command):
            raise Refused("kordoc 실행 경로를 찾을 수 없습니다.")
        return command
    found = shutil.which(path) if path else None
    if found is None and path and Path(path).is_file():
        found = path
    if found is None:
        raise Refused("kordoc 을 찾을 수 없습니다. --kordoc 으로 실행 파일이나 cli.js 경로를 알려 주세요.")
    found = Path(found).resolve()
    if found.suffix.lower() != ".js":
        return [str(found)]
    node = found.parents[2] / "node.exe" if len(found.parents) > 2 else None
    if node is None or not node.is_file():
        node = shutil.which("node")
    if node is None:
        raise Refused("Node.js 를 찾을 수 없습니다.")
    return [str(Path(node).resolve()), str(found)]


def _run_kordoc(argv: list[str], interrupt: Event | None, **options) -> int:
    if interrupt is None:
        return subprocess.run(argv, timeout=TIMEOUT_SECONDS, **options).returncode
    if interrupt.is_set():
        raise InterruptedError
    with subprocess.Popen(argv, **options) as child:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        try:
            while not interrupt.is_set():
                try:
                    return child.wait(timeout=min(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
            raise InterruptedError
        finally:
            if child.poll() is None:
                child.kill()


def _markdown(command: list[str], name: str, data: bytes, *, interrupt: Event | None = None) -> str:
    with tempfile.TemporaryDirectory(prefix="rm-convert-") as scratch:
        document = Path(scratch) / f"document{Path(name).suffix.lower()}"
        output = Path(scratch) / "out.md"
        document.write_bytes(data)
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
        env.update({"KORDOC_OFFLINE": "1", "KORDOC_NO_HANCOM": "1", "HOME": scratch, "USERPROFILE": scratch,
                    "TMPDIR": scratch, "TEMP": scratch, "TMP": scratch})
        code = _run_kordoc(
            [*command, str(document), "-o", str(output), "--ocr-mode", "off", "--no-images", "--silent"],
            cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            interrupt=interrupt,
        )
        if code != 0 or not output.is_file():
            raise ValueError("문서를 읽지 못했습니다")
        text = output.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError("글자가 없습니다(스캔 문서일 수 있습니다)")
    return text


def hangul_renderer(kordoc: str | tuple[str, str], interrupt: Event) -> Callable[[str, bytes], bytes]:
    command = kordoc_command(kordoc)

    def render(name: str, data: bytes) -> bytes:
        try:
            body = _markdown(command, name, data, interrupt=interrupt)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError() from exc
        return _with_title(name, body)

    return render


def _with_title(name: str, body: str) -> bytes:
    front = yaml.safe_dump({"title": name}, allow_unicode=True)
    return f"---\n{front}---\n\n{body}".encode("utf-8")


@contextmanager
def _read_source(source: Path, rel: str):
    path = source / rel
    if path.resolve() != path:
        raise OSError("link")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        yield handle, [info.st_mtime_ns, info.st_size, info.st_dev, info.st_ino, info.st_ctime_ns]


def _remove_copy(copy: Path, rel: str, entry: dict) -> tuple[bool, str]:
    target = _target(copy, rel)
    state = "other" if target is None else _state(target, entry)
    if state == "other":
        return False, "사본이 바뀌어 지우지 않았습니다"
    if state == "missing":
        return False, ""
    target.unlink()
    folder = target.parent
    while folder != copy and not any(folder.iterdir()):
        folder.rmdir()
        folder = folder.parent
    return True, ""


def _drop_outdated_copy(copy: Path, rel: str, record: dict) -> None:
    entry = record["files"].get(rel)
    if entry and not _remove_copy(copy, rel, entry)[1]:
        del record["files"][rel]
        _save_record(copy, record)


def _update_copy(render: Callable[[str, bytes], str] | None, source: Path, copy: Path, rel: str, record: dict) -> bool:
    files = record["files"]
    entry = files.get(rel, {})
    target = _target(copy, rel)
    state = "other" if target is None else _state(target, entry)
    if target is None or (state == "other" and entry):
        raise ValueError("사본 자리에 다른 파일이나 링크가 있어 그대로 두었습니다")
    with _read_source(source, rel) as (handle, signature):
        if state == "ours" and entry.get("signature") == signature:
            handle.read(1)
            return False
        original = handle.read()
    if _is_markdown(rel):
        data = original
    else:
        try:
            if render is None:
                raise ValueError(NO_CONVERTER)
            body = render(rel, original)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            _drop_outdated_copy(copy, rel, record)
            raise
        data = _with_title(Path(rel).name, body)
    if state == "other" and target.read_bytes() != data:
        raise ValueError("사본 자리에 다른 파일이 있어 그대로 두었습니다")
    files[rel] = {"sha": _digest(data), "old_sha": _digest(target.read_bytes()) if state == "ours" else None,
                  "signature": None}
    _save_record(copy, record)
    _write(target, data)
    files[rel] = {"sha": _digest(data), "signature": signature}
    _save_record(copy, record)
    return True


def folder_identity(source: Path) -> list[int]:
    if source.resolve(strict=True) != source:
        raise OSError("redirected source folder")
    info = source.stat()
    return [info.st_dev, info.st_ino]


def connected_folder(settings: dict) -> Path:
    source = Path(settings["folder"])
    if folder_identity(source) != settings["identity"]:
        raise OSError("connected folder changed")
    return source


def readable_copies(copy: Path) -> set[Path]:
    try:
        settings = json.loads((copy.parent / "source.json").read_text(encoding="utf-8"))
        source = connected_folder(settings)
        if any(_is_meeting_folder(folder) for folder in (source, *source.parents)):
            return set()
        files = _load_record(copy, source)["files"]
        found, _, _ = _scan(source)
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    readable = set()
    for rel in found:
        entry = files.get(rel)
        if not entry:
            continue
        try:
            target = _target(copy, rel)
            if target is None or not stat.S_ISREG(target.lstat().st_mode):
                continue
            with _read_source(source, rel) as (handle, signature):
                handle.read(1)
                if entry.get("signature") == signature and _digest(target.read_bytes()) == entry.get("sha"):
                    readable.add(target)
        except OSError:
            continue
    return readable


def convert(source: str | Path, copy: str | Path, *, app_data: list[str | Path],
            kordoc: str | list[str] | tuple[str, ...] | None,
            should_stop: Callable[[], bool] = lambda: False, drop_unconfirmed: bool = False,
            interrupt: Event | None = None) -> dict:
    """With no `kordoc`, only Markdown files are copied and the other documents are listed as failed."""
    started = time.monotonic()
    source, copy = Path(source), Path(copy)
    if drop_unconfirmed:
        if source.resolve() != source or copy.resolve() != copy:
            raise OSError("redirected conversion folder")
    else:
        source, copy = source.resolve(), copy.resolve()
    check_folders(source, copy, [Path(item).resolve() for item in app_data])
    render = None
    if kordoc is not None:
        markdown = _markdown if interrupt is None else partial(_markdown, interrupt=interrupt)
        render = partial(markdown, kordoc_command(kordoc))
    try:
        with os.scandir(source):
            pass
    except OSError:
        raise Refused("원본 폴더를 읽지 못했습니다. 사본은 그대로 두었습니다.") from None

    converted = unchanged = removed = 0
    stopped = False
    failed: list[tuple[str, str]] = []
    _load_record(copy, source)
    with _lock(copy):
        record = _load_record(copy, source)
        files: dict = record["files"]
        _save_record(copy, record)
        found, complete, meetings = _scan(source)

        for rel in sorted(set(files) - set(found)) if complete or drop_unconfirmed else []:
            try:
                gone, reason = _remove_copy(copy, rel, files[rel])
                if reason:
                    failed.append((rel, reason))
                    continue
                removed += gone
                del files[rel]
                _save_record(copy, record)
            except OSError:
                failed.append((rel, "사본을 지우지 못했습니다"))

        for rel in found:
            if should_stop():
                stopped = True
                break
            try:
                if _update_copy(render, source, copy, rel, record):
                    converted += 1
                else:
                    unchanged += 1
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                if interrupt is not None and interrupt.is_set():
                    stopped = True
                    break
                if drop_unconfirmed:
                    _drop_outdated_copy(copy, rel, record)
                reason = ("시간 안에 끝나지 않았습니다" if isinstance(exc, subprocess.TimeoutExpired)
                          else "파일을 읽거나 쓰지 못했습니다" if isinstance(exc, (OSError, UnicodeError))
                          else str(exc))
                kept = "이전 사본이 있으면 그대로입니다" if rel in files else "이 문서의 사본은 없습니다"
                failed.append((rel, f"{reason}. {kept}"))

    return {"converted": converted, "unchanged": unchanged, "removed": removed, "failed": failed,
            "stopped": stopped, "documents": len(found), "complete": complete, "meetings": meetings, "seconds": round(time.monotonic() - started, 1)}


def run(source: str, copy: str, app_data: list[str], kordoc: str) -> int:
    print(NOTICE)
    app_data = [*app_data, *(os.environ[name] for name in APP_DATA_ENV if os.environ.get(name, "").strip())]
    try:
        report = convert(source, copy, app_data=app_data, kordoc=kordoc)
    except Refused as exc:
        print(f"변환하지 않았습니다. {exc}")
        return 1
    print(f"새로 변환 {report['converted']}건, 그대로 {report['unchanged']}건, "
          f"사본 삭제 {report['removed']}건, 실패 {len(report['failed'])}건 ({report['seconds']}초)")
    if report["meetings"]:
        print(f"회의 폴더({MEETING_MARK} 이 있는 폴더) {report['meetings']}곳은 넣지 않았습니다.")
    if not report["complete"]:
        print("원본 폴더 일부를 읽지 못해 사본을 지우지 않았습니다. 폴더 권한과 연결을 확인하고 다시 실행해 주세요.")
    for rel, reason in report["failed"]:
        print(f"실패: {rel} - {reason}")
    return 1 if report["failed"] or not report["complete"] else 0
