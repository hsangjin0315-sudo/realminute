from __future__ import annotations

import hashlib
from typing import Any

from ..fileio import read_session_bytes, read_session_text
from ..info_cas import token, unit_value
from ..job import is_user_edit_record
from ..speech_languages import clean_meeting_language
from .inputs import INPUTS_SECTION_MARKER, _transcript_base_is_torn, _transcript_bundle_data


_INFO_FIELDS = ("title", "project", "project_source", "project_id",
                "meeting_date", "meeting_time", "venue", "agenda", "meeting_purpose")


def _meeting_info_tokens(meeting_meta: dict, participants: dict | None) -> dict:
    fields = {key: meeting_meta.get(key) or "" for key in _INFO_FIELDS}
    if meeting_meta.get("title_source") != "explicit":
        fields["title"] = ""
    if participants is not None:
        fields["participants"] = participants
    return {key: token(value) for key, value in fields.items()}


def usable_transcript_id(session: Any) -> str | None:
    receipt = session.last_transcript_receipt or {}
    if not isinstance(receipt, dict) or receipt.get("mode") != "live":
        return None
    expected = receipt.get("transcript_json_sha256")
    try:
        path = session.session_dir / "transcription_bundle.json"
        if (path.is_symlink() or session.bundle_path.is_symlink()
                or not session.bundle_path.is_file() or session.bundle_path.stat().st_size == 0):
            return None
        raw = read_session_bytes(path)
        data = _transcript_bundle_data(raw)
        if not data or not any(segment["text"].strip() for segment in data["segments"]):
            return None
        digest = hashlib.sha256(raw).hexdigest()
        if expected:
            return digest if digest == expected else None
        markdown = read_session_text(session.bundle_path, encoding="utf-8").split(INPUTS_SECTION_MARKER)[0]
        if not _transcript_base_is_torn(markdown, data["segments"]):
            return digest
    except (OSError, ValueError):
        pass
    return None


def capture_authoring_inputs(
    session: Any, meeting_meta: dict, *, bundled_participants: dict | None = None,
) -> dict:
    receipt = session.last_transcript_receipt
    memo_only = isinstance(receipt, dict) and receipt.get("mode") == "memo_only"
    return {
        "transcript_json_sha256": "" if memo_only else usable_transcript_id(session),
        "meeting_info": _meeting_info_tokens(meeting_meta, bundled_participants),
    }


def writing_version(index: Any, version: int | None = None) -> tuple[int | None, dict]:
    if not isinstance(index, dict) or not isinstance(index.get("versions"), list):
        return None, {}
    records = {
        record["version"]: record for record in index["versions"]
        if isinstance(record, dict) and type(record.get("version")) is int
    }
    if version is None:
        version = index.get("current_version")
    while type(version) is int and version in records:
        record = records[version]
        trace = record.get("trace")
        if isinstance(trace, dict) and isinstance(trace.get("rebuild_inputs"), dict):
            return version, trace["rebuild_inputs"]
        base = record.get("base_version")
        if not is_user_edit_record(record) or type(base) is not int or base >= version or base not in records:
            return version, {}
        version = base
    return None, {}


def source_rebuild_inputs(index: Any, version: int) -> dict | None:
    source_version, inputs = writing_version(index, version)
    if source_version is None:
        return None
    return {"legacy_version": source_version, **inputs}


def stored_info_tokens(session: Any) -> dict:
    meta = {key: getattr(session, key, "") for key in (*_INFO_FIELDS, "title_source")}
    return _meeting_info_tokens(meta, unit_value(session, "participants"))


def project_identity(session: Any) -> list[str]:
    return [getattr(session, key, "") or "" for key in ("project", "project_source", "project_id")]


def info_keys(field: str) -> tuple[str, ...]:
    if field == "participants_text":
        return ("participants",)
    if field == "project":
        return ("project", "project_source", "project_id")
    return (field,)


def amend_rebuild_inputs(inputs: dict | None, updates: dict) -> dict:
    return {
        **(inputs or {}),
        "meeting_info": {**((inputs or {}).get("meeting_info") or {}), **updates},
    }


def remember_legacy_info_edit(session: Any, index: Any, before: dict) -> None:
    version, inputs = writing_version(index)
    known = inputs.get("meeting_info") or {}
    current = stored_info_tokens(session)
    if version is None or not any(
        key not in known and before[key] != current[key] for key in before
    ):
        return
    baseline = session.rebuild_edit_baseline
    if baseline.get("version") != version:
        session.rebuild_edit_baseline = {"version": version, "meeting_info": before}


def recommendations(session: Any, index: Any, *, confirmed: bool) -> dict:
    with session._lock:
        version, inputs = writing_version(index)
        transcript_id = usable_transcript_id(session)
        receipt = session.last_transcript_receipt if transcript_id else {}
        submitted = receipt.get("adopted_speech_language") or receipt.get("speech_language")
        applied = clean_meeting_language(submitted) if submitted else None
        current = clean_meeting_language(session.speech_language)
        written = inputs.get("transcript_json_sha256")
        info = inputs.get("meeting_info")
        baseline = session.rebuild_edit_baseline
        if baseline and baseline.get("version") in (version, inputs.get("legacy_version")):
            info = {**(baseline.get("meeting_info") or {}), **(info or {})}
        try:
            has_audio = session.effective_audio_path(build=False).stat().st_size > 0
        except OSError:
            has_audio = False
        allowed = (
            not confirmed and not session.backup_of and has_audio
            and session.status not in ("preparing", "deleted")
            and not (session.status == "recording" and session.recording_source == "portal_recording")
        )
        return {
            "speech_language_changed": current != applied if current and applied and transcript_id else None,
            "transcript_changed": transcript_id != written if transcript_id and isinstance(written, str) else None,
            "meeting_info_changed": (
                any(state_value != info[key] for key, state_value in stored_info_tokens(session).items()
                    if key in info)
                if isinstance(info, dict) and info else None
            ),
            "can_retranscribe": allowed,
            "can_rewrite": allowed and bool(transcript_id) and version is not None,
        }
