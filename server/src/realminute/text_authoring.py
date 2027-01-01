from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from typing import Any, Iterator

from . import authoring_choices, memo_lines
from .fileio import read_session_bytes, read_session_text
from .job import SessionLock
from .recording.inputs import transcript_bundle_is_memo_only
from .text_runner import CompanyRun

SKIPPED_ATTACHMENTS = "이 작성 방식은 첨부 파일을 읽지 않았습니다. 첨부에만 있는 내용을 확인하세요."
CHANGED = ("작성하는 동안 녹취·메모·참석자·회의 정보·회의록이 바뀌어 AI 결과를 버렸습니다. "
           "다시 눌러 주세요.")


def _text(path) -> str:
    return read_session_text(path, encoding="utf-8").strip() if path.is_file() else ""


def material(session: Any) -> dict:
    typed = [_text(session.memo_raw_path)]
    typed += [str(block.get("text") or "").strip() for block in memo_lines.read_blocks(session)]
    return {
        "memo": "\n".join(part for part in typed if part),
        "participants": _text(session.participants_raw_path),
        "memo_only_reason": "transcript_low" if transcript_bundle_is_memo_only(session) else None,
    }


def basis(session: Any) -> tuple:
    bundle = session.bundle_path
    index = session.session_dir / "minutes" / "index.json"
    try:
        current = json.loads(read_session_text(index, encoding="utf-8")).get("current_version")
    except (FileNotFoundError, ValueError, AttributeError):
        current = None
    sent = material(session)
    return (hashlib.sha256(read_session_bytes(bundle)).hexdigest() if bundle.is_file() else "",
            sent["memo"], sent["participants"], session.title, session.agenda, session.venue,
            session.meeting_date, session.meeting_time, session.meeting_time_source,
            session.participants_status, session.meeting_purpose, current)


_TEXT_SUFFIXES = (".txt", ".md", ".csv", ".tsv", ".json", ".srt", ".vtt")


def attachments(session: Any) -> tuple[str, list[str]]:
    from .recording.pipeline import OFFICE_TEXT_SUFFIXES, _session_extra_inputs

    notices: list[str] = []
    texts, attached = [], session.attachments_dir.resolve()
    for path in _session_extra_inputs(session, extraction_notices=notices):
        extracted = path.parent.name == "attachment_text"
        if not extracted and path.parent != attached:
            continue
        name = path.name.removesuffix(".txt") if extracted else path.name
        text = None
        if extracted or path.suffix.lower() in _TEXT_SUFFIXES:
            try:
                text = read_session_text(path, encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                pass
        if text is None:
            if path.suffix.lower() not in OFFICE_TEXT_SUFFIXES:
                notices.append(f"첨부 {name} 확인 필요: 글자를 읽지 못해 AI에 보내지 않았습니다.")
        elif text:
            texts.append(f"[{name}]\n{text}")
    return "\n\n".join(texts), [n.replace("원본 파일을 전달했습니다", "AI에 보내지 않았습니다") for n in notices]


def skips_attachments(session: Any, choice) -> bool:
    return choice.tools is None and authoring_choices.host_for(session.session_dir.parent) is None


def inputs(session: Any, should_cancel, choice) -> dict:
    host = authoring_choices.host_for(session.session_dir.parent)
    if choice.tools is not None and choice.places is None:
        from .recording.meeting_paths import session_meeting_meta

        texts, notices = attachments(session)
        profile = getattr(session, "doc_profile", None) or {}
        return {**material(session), "attachments": texts, "note": " ".join(notices), "company": CompanyRun(
            searches=choice.tools.search_consent is not None, project=session_meeting_meta(session)["project"],
            external=profile.get("usage") == "외부제출형")}
    sent = {**material(session), **(host.inputs(session, should_cancel, choice) if host else {})}
    if choice.tools is not None:
        from .recording.meeting_paths import session_meeting_meta

        sent["company"] = CompanyRun(searches=choice.tools.search_consent is not None,
                                     project=session_meeting_meta(session)["project"])
    return sent


@contextmanager
def admit(session: Any, expected: tuple) -> Iterator[bool]:
    lock = SessionLock(session.session_dir / "edit.lock")
    if not lock.acquire():
        yield False
        return
    try:
        with session._lock:
            yield basis(session) == expected
    finally:
        lock.release()
