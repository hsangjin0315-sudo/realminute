from __future__ import annotations

import json
from pathlib import Path

from .failure_cause import safe_to_show
from .fileio import atomic_write_text
from .publish import AdapterPublisher

SETTINGS = "solo_settings.json"
NO_FOLDER = "첫 설정에서 위키 폴더를 고르세요."
MISSING_FOLDER = "위키 폴더를 찾을 수 없습니다. 첫 설정에서 폴더를 다시 고르세요."


def load(data: Path) -> dict:
    try:
        value = json.loads((Path(data) / SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def update(data: Path, **changes) -> None:
    value = {key: item for key, item in {**load(data), **changes}.items() if item}
    atomic_write_text(Path(data) / SETTINGS, json.dumps(value, ensure_ascii=False, indent=1), refuse_symlink=True)


def folder_problem(data: Path, folder: str) -> str:
    path = Path(folder)
    if not path.is_absolute() or not path.is_dir():
        return "이 PC에 있는 폴더의 전체 경로를 적어 주세요."
    path, data = path.resolve(), Path(data).resolve()
    if path.is_relative_to(data) or data.is_relative_to(path):
        return "회의를 저장하는 폴더와 겹치지 않는 폴더를 고르세요."
    return ""


class FolderPublisher:
    def __init__(self, data: Path):
        self.data = Path(data)

    def _folder(self) -> str:
        return str(load(self.data).get("wiki_dir") or "")

    def unavailable_reason(self) -> str:
        folder = self._folder()
        if not folder:
            return NO_FOLDER
        return MISSING_FOLDER if folder_problem(self.data, folder) else ""

    def preview_location(self, document_id: str, version: int):
        folder = self._folder()
        return str(Path(folder) / "meetings") if folder else None

    def _adapter(self):
        from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

        return MarkdownFolderAdapter(Path(self._folder()), glossary_dir=self.data / "glossary")

    def unpublish(self, session_id, known_ids, keep_dir, only_known=False):
        problem = self.unavailable_reason()
        if problem:
            return {"state": "failed", "ids": [], "missing": [], "error": problem}
        return AdapterPublisher(self._adapter()).unpublish(session_id, known_ids, keep_dir, only_known)

    def publish(self, request, checkpoint):
        if self.unavailable_reason():
            raise safe_to_show(ValueError(self.unavailable_reason()))
        folder = Path(self._folder())
        adapter = self._adapter()
        if not (folder / adapter.projects_dir).is_dir():
            request = {**request, "project": "", "project_id": ""}
        return AdapterPublisher(adapter).publish(request, checkpoint)
