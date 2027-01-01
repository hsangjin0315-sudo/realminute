from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Callable

from . import fileio
from .ai import send
from .failure_cause import safe_to_show

log = logging.getLogger(__name__)

MODEL_NAME = "Qwen3-Embedding-0.6B-Q8_0.gguf"
MODEL_URL = send.EMBEDDING_MODEL_URL
MODEL_SHA256 = "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439"
URL_ENV = "REALMINUTE_EMBEDDING_URL"
SHA256_ENV = "REALMINUTE_EMBEDDING_SHA256"
AUTO_ENV = "REALMINUTE_EMBEDDING_AUTO"
MAX_BYTES = send.MAX_MODEL_BYTES
CHUNK_LIMIT = 16 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")


class Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        safe_to_show(self)


def valid_hash(sha256: str) -> bool:
    return isinstance(sha256, str) and _HEX.fullmatch(sha256.strip().lower()) is not None


def valid_source(url: str, sha256: str) -> bool:
    return valid_hash(sha256) and send.allowed_model_url(url)


def expected_hash(environ=os.environ) -> str:
    return (environ.get(SHA256_ENV) or MODEL_SHA256).strip().lower()


def source(environ=os.environ) -> tuple[str, str] | None:
    auto = environ.get(AUTO_ENV) == "1"
    if not auto and not environ.get(SHA256_ENV):
        return None
    url = (environ.get(URL_ENV) or (MODEL_URL if auto else "")).strip()
    digest = expected_hash(environ)
    return (url, digest) if valid_source(url, digest) else None


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def matches(path: Path, expected: str) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(mode) and digest(path) == expected.strip().lower()


def _redirected(directory: Path) -> bool:
    expected = os.path.join(os.path.realpath(directory.parent), directory.name)
    return os.path.normcase(os.path.realpath(directory)) != os.path.normcase(expected)


def _safe_directory(directory: Path) -> Path:
    result = Path(directory).absolute()
    if os.path.lexists(result) and _redirected(result):
        raise Refused("모델을 놓을 폴더가 링크입니다.")
    result.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in (MODEL_NAME, MODEL_NAME + ".part"):
        if (result / name).is_symlink():
            raise Refused("모델 파일 자리에 링크가 있습니다.")
    return result


def _safe_import_source(path: str | Path) -> Path:
    src = Path(path)
    if not src.is_absolute() or ".." in src.parts:
        raise Refused("모델 파일의 전체 경로를 확인하세요.")
    for prefix in (src, *src.parents):
        if prefix.is_symlink():
            raise Refused("링크 경로에 있는 모델 파일은 반입할 수 없습니다.")
    if not src.is_file():
        raise Refused("모델 파일을 찾을 수 없습니다.")
    return src


def _install(part: Path, target: Path, expected: str) -> None:
    if not matches(part, expected):
        part.unlink(missing_ok=True)
        raise Refused("모델 파일의 해시가 맞지 않아 반입하지 않았습니다.")
    os.chmod(part, 0o600)
    os.replace(part, target)


def download(directory: Path, url: str, expected: str, *, stop: Callable[[], bool] = lambda: False,
             limit: int = CHUNK_LIMIT) -> dict:
    if not valid_source(url, expected):
        raise Refused("모델 받기 주소나 해시를 확인하세요.")
    folder = _safe_directory(directory)
    expected = expected.strip().lower()
    target, part = folder / MODEL_NAME, folder / (MODEL_NAME + ".part")
    if matches(target, expected):
        return {"state": "ready", "done": 0, "total": 0}
    offset = part.stat().st_size if part.is_file() else 0
    if offset > MAX_BYTES:
        part.unlink()
        offset = 0
    try:
        size, total, complete = send.fetch_model_part(
            url, part, offset=offset, limit=limit, max_bytes=MAX_BYTES, stop=stop)
    except OSError:
        return {"state": "missing_model", "done": 0, "total": 0}
    if size > MAX_BYTES or (total is not None and total > MAX_BYTES):
        part.unlink(missing_ok=True)
        raise Refused("모델 파일이 너무 큽니다.")
    if not complete:
        return {"state": "downloading", "done": size, "total": total or 0}
    _install(part, target, expected)
    return {"state": "ready", "done": 0, "total": 0}


def import_file(path: str | Path, directory: Path, expected: str) -> Path:
    if not valid_hash(expected):
        raise Refused("확인할 모델 해시가 없습니다.")
    src = _safe_import_source(path)
    if src.stat().st_size > MAX_BYTES:
        raise Refused("모델 파일이 너무 큽니다.")
    folder = _safe_directory(directory)
    if src.resolve().is_relative_to(folder.resolve()):
        raise Refused("모델 폴더 안의 파일은 반입할 수 없습니다.")
    target = folder / MODEL_NAME
    staging = tempfile.TemporaryDirectory(dir=folder)
    try:
        part = Path(staging.name) / MODEL_NAME
        with src.open("rb") as reader, fileio.open_session_write(part, "wb") as output:
            while chunk := reader.read(1024 * 1024):
                if output.tell() + len(chunk) > MAX_BYTES:
                    raise Refused("모델 파일이 너무 큽니다.")
                output.write(chunk)
        _install(part, target, expected)
    finally:
        try:
            staging.cleanup()
        except OSError:
            log.warning("could not remove the model import staging directory")
    try:
        (folder / (MODEL_NAME + ".part")).unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove the partial model download")
    return target
