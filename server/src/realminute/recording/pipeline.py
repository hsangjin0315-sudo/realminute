"""The minutes pipeline after transcription: authoring, review, traces and glossary harvest."""
from __future__ import annotations

import json
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from .. import access, prior_minutes
from .. import reference_consent
from .. import context as minutes_context
from ..failure_cause import safe_to_show, public_error, user_facing_error
from ..fileio import atomic_write_bytes, atomic_write_text, read_session_text, write_session_text
from ..job import gate_receipt_path
from ..job import PENDING_QUESTIONS_FILENAME
from ..job import _artifact_json
from ..job import _load_minutes_index
from ..job import append_chat_message
from ..job import atomic_write_json
from ..job import build_authoring_argv
from ..job import build_claude_authoring_argv
from ..model_guard import ModelInputsRefused, RECORDING_SUFFIXES, is_session_file
from ..job import build_review_runner
from ..job import call_paid_model
from ..job import codex_quota_exhausted
from ..job import collect_minutes_outputs
from ..job import gate_receipt_source_files, review_reference_folders
from ..job import harvest_glossary_learned
from ..job import next_minutes_version
from ..job import version_reference_sources
from ..job import normalize_doc_profile
from ..job import read_declared_pending_questions
from ..job import read_pending_questions
from ..job import register_skill_outputs
from ..job import set_current_minutes_version
from ..job import sha256_text
from ..job import skill_input_names
from ..job import skill_version_digest
from ..meeting_purpose import clean_purpose
from .. import text_authoring
from ..authoring_choices import Choice, refusal, runner_for, writer_for
from ..text_runner import TextRunner
from ..minutes_artifacts import MinutesArtifacts
from ..review_changes import read_changes as read_review_changes
from typing import TYPE_CHECKING
from . import config
from .config import _transcriber, log
from .meeting_paths import prepare_weekly_plan_input, resolve_canonical_meeting_paths, session_meeting_meta
from .rebuild import amend_rebuild_inputs, capture_authoring_inputs, info_keys, project_identity, stored_info_tokens

if TYPE_CHECKING:
    from .session import RecordingSession

def _simulated_pipeline_result(
    session: RecordingSession,
    *,
    sim_bundle_path: Path,
    bundle_content: str,
    profile: Optional[Dict[str, Any]],
    meeting_date: Optional[str],
) -> Dict[str, Any]:
    """dry-run 모의 결과 생성. 세션 live 상태를 절대 바꾸지 않는다.

    건드리지 않는 것: `meeting_input_bundle.md`, `transcription_bundle.json`,
    `last_transcript_receipt`, `doc_profile`, `meeting_date`, `review_stage`,
    `minutes_current_version`, `minutes/` 판본. 입력 번들은 simulated 경로에만 쓴다.
    """
    # 정본 경로는 표시용으로만 계산하고, 해석 실패해도 모의는 계속한다.
    raw_bundle_path: Optional[Path] = None
    wiki_minutes_path: Optional[Path] = None
    try:
        canonical_paths = resolve_canonical_meeting_paths(
            title=session.title,
            project=session.project,
            created_at=session.created_at,
            project_id=access.plain_project("", "", getattr(session, "project_id", ""))[2],
        )
        raw_bundle_path = canonical_paths["raw_bundle_path"]
        wiki_minutes_path = canonical_paths["wiki_minutes_path"]
    except Exception as exc:
        canonical_note = f"정본 경로 해석 실패(표시만, 모의 계속): {public_error(exc)}"
    else:
        canonical_note = None

    doc_profile, needs_confirmation = normalize_doc_profile(
        profile if profile is not None else getattr(session, "doc_profile", None)
    )
    effective_meeting_date = meeting_date or getattr(session, "meeting_date", None)
    if not effective_meeting_date:
        needs_confirmation.append("meeting_date 미확인 — 실제 회의일 확인 필요 (생성일과 분리 표기)")
    if canonical_note:
        needs_confirmation.append(canonical_note)
    needs_confirmation.append("dry-run 모의 결과 — 운영 판본 미갱신, 계약 검증 기록만")

    meeting_meta = session_meeting_meta(session, effective_meeting_date)
    authoring_argv = build_authoring_argv(
        sim_bundle_path, doc_profile, meeting_meta,
        session.session_dir,
    )

    return {
        "session_id": session.session_id,
        "bundle_path": str(sim_bundle_path.resolve()),
        "bundle_sha256": sha256_text(bundle_content) if bundle_content else "",
        "canonical_raw_path": str(raw_bundle_path) if raw_bundle_path else None,
        "canonical_wiki_path": str(wiki_minutes_path) if wiki_minutes_path else None,
        "canonical_written": False,
        "write_canonical_requested": False,
        "authoring_argv": authoring_argv,
        "authoring_argv_display": " ".join(f"'{a}'" if " " in a else a for a in authoring_argv),
        "doc_profile": doc_profile,
        "needs_confirmation": needs_confirmation,
        "meeting_date": effective_meeting_date,
        "created_at": session.created_at.isoformat(),
        "minutes_version": None,
        "minutes_sha256": None,
        "minutes_stage": "simulated",
        "validation_errors": [],
        "author_error": None,
        "review_stage": "simulated",
        "transcript_reused": False,
        "mode": "dry-run",
    }


def trigger_meeting_pipeline_integration(
    session: RecordingSession,
    *,
    transcription_output: str = "",
    dry_run: bool = True,
    write_canonical: bool = False,
    notify_telegram: bool = False,
    profile: Optional[Dict[str, Any]] = None,
    meeting_date: Optional[str] = None,
    authoring_runner: Any = None,
    allow_transcription: bool = True,
    bundled_participants: Optional[Dict[str, str]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    mcp_reference_path: Path | None = None,
    search_status: str = "",
    choice: Optional[Choice] = None,
    account_id: Optional[str] = None,
    gate: Optional[Callable[[], Optional[str]]] = None,
    write_gate: Optional[Callable[[], Optional[str]]] = None,
    prior_selection: prior_minutes.Selection | None = None,
) -> Dict[str, Any]:
    """전사 완료 후 회의록 작성 연계와 검토 대기 등록을 수행합니다 (live 전용).

    설계 1·2단계 범위:
    - 녹음·전사 API에서 정본(raw/wiki) 쓰기와 실제 알림 발송은 하지 않는다.
      `write_canonical=True` / (live + `notify_telegram=True`) 요청은 발행 단계
      우회로 보고 오류로 거절한다.
    - dry-run은 이 함수 앞단에서 `_simulated_pipeline_result`로 조기 분리된다.
      모의 결과만 반환하고 live 번들·JSON·영수증·프로필·검토 단계를 덮어쓰지 않는다.
    - `meeting-minutes-pipeline`은 스킬(작성 규칙)이므로 CLI처럼 실행하지
      않는다. 실제 작성은 배정 실행기(opencode) argv 계약으로 연결하고,
      출력 텍스트를 받아 서버가 검증·판본 저장한다.
    """
    # 0. 발행 단계 우회 차단: 정본 쓰기·실제 알림 요청은 거절 (쓰지 않고 끝내지 않음)
    if write_canonical:
        raise safe_to_show(ValueError(
            "거절: 녹음·전사 API의 정본(raw/wiki) 쓰기는 발행 단계 우회이므로 "
            "처리하지 않습니다. 검토·발행 단계에서 승인된 판본으로 요청하십시오."
        ))
    if notify_telegram and not dry_run:
        raise safe_to_show(ValueError(
            "거절: 녹음·전사 API의 실제 알림 발송은 처리하지 않습니다. "
            "dry-run으로만 접수합니다."
        ))

    # dry-run 조기 분리: 모의 결과만 반환하고 live 상태를 절대 덮어쓰지 않는다.
    if dry_run:
        sim_bundle_path = session.session_dir / "simulated_input_bundle.md"
        try:
            run_transcription_pipeline = _transcriber().run_transcription_pipeline
            session.check_transcription_audio()
            res = run_transcription_pipeline(
                audio_path=session.decodable_audio_path(),
                notes_path=session.notes_path,
                project=session.project,
                output_md=sim_bundle_path,
                dry_run=True,
            )
            bundle_content = res["markdown"]
        except Exception:
            bundle_content = (
                f"# 회의 원시 전사록 및 통합 컨텍스트 (모의)\n\n"
                f"- **오디오 파일**: `{session.audio_path}`\n"
                f"- **프로젝트**: `{session.project}`\n\n"
                f"## [전사 출력]\n\n"
                f"{transcription_output}\n"
            )
            write_session_text(sim_bundle_path, bundle_content, encoding="utf-8")
        return _simulated_pipeline_result(
            session,
            sim_bundle_path=sim_bundle_path,
            bundle_content=bundle_content,
            profile=profile,
            meeting_date=meeting_date,
        )

    # 1. 입력 번들 파일 생성/확인
    bundle_path = session.bundle_path
    if not bundle_path.exists() or bundle_path.stat().st_size == 0:
        if not allow_transcription:
            raise safe_to_show(FileNotFoundError("저장된 녹취록을 다시 읽을 수 없어 회의록 작성을 멈췄습니다."))
        try:
            run_transcription_pipeline = _transcriber().run_transcription_pipeline
            session.check_transcription_audio()
            res = run_transcription_pipeline(
                audio_path=session.decodable_audio_path(),
                notes_path=session.notes_path,
                project=session.project,
                output_md=bundle_path,
                dry_run=dry_run,
            )
            bundle_content = res["markdown"]
        except Exception:
            bundle_content = (
                f"# 회의 원시 전사록 및 통합 컨텍스트\n\n"
                f"- **오디오 파일**: `{session.audio_path}`\n"
                f"- **프로젝트**: `{session.project}`\n\n"
                f"## [실시간 타임스탬프 메모]\n\n"
                f"{read_session_text(session.notes_path, encoding='utf-8') if session.notes_path.exists() else ''}\n\n"
                f"## [전사 출력]\n\n"
                f"{transcription_output}\n"
            )
            write_session_text(bundle_path, bundle_content, encoding="utf-8")
    else:
        bundle_content = read_session_text(bundle_path, encoding="utf-8")

    # 2. 정본 경로 계산 (표시용 — 쓰기는 하지 않음, 해석 실패는 오류 전파)
    canonical_paths = resolve_canonical_meeting_paths(
        title=session.title,
        project=session.project,
        created_at=session.created_at,
        project_id=access.plain_project("", "", getattr(session, "project_id", ""))[2],
    )
    raw_bundle_path = canonical_paths["raw_bundle_path"]
    wiki_minutes_path = canonical_paths["wiki_minutes_path"]

    # 3. 정본 쓰기 없음 (설계 1·2단계: 입력 번들로 위키 완료 표시 금지)
    canonical_written = False

    # 5. 문서 프로필 정규화 (입력받거나 기본값/미확인 표기)
    doc_profile, needs_confirmation = normalize_doc_profile(
        profile if profile is not None else getattr(session, "doc_profile", None)
    )
    effective_meeting_date = meeting_date or getattr(session, "meeting_date", None)
    if not effective_meeting_date:
        needs_confirmation.append("meeting_date 미확인 — 실제 회의일 확인 필요 (생성일과 분리 표기)")

    # 6. 실제 작성 실행기 argv 계약 (리스트 — shell 문자열 실행 금지).
    #    `--dir`는 저장소 루트다. `sandbox_dir`(세션 폴더)는 출력 경로·판본
    #    번호 계산과 지시문 절대경로용으로만 쓴다.
    #    선택 자료(메모 원문·첨부)는 -f 추가 입력으로도 전달한다 (결함 1).
    with session._lock:
        meeting_meta = session_meeting_meta(session, effective_meeting_date)
        mcp_project = project_identity(session) if mcp_reference_path is not None else None
        rebuild_inputs = capture_authoring_inputs(
            session, meeting_meta, bundled_participants=bundled_participants,
        )
    attachment_notices: List[str] = []
    extra_inputs = _session_extra_inputs(session, extraction_notices=attachment_notices)
    needs_confirmation.extend(attachment_notices)
    if choice is None:
        choice = (writer_for(session.session_dir.parent, session.author_model, account_id)
                  if account_id is not None else writer_for(session.session_dir.parent, session.author_model))
    blocked = reference_consent.blocked_run(choice)
    if blocked:
        raise safe_to_show(ValueError(blocked))
    if choice and choice.legacy_reference_confirmed and write_gate and (refused := write_gate()):
        raise safe_to_show(ValueError(refused))
    weekly_plan_path = (prepare_weekly_plan_input(session, effective_meeting_date)
                        if choice and choice.excerpts and choice.tools is None else None)
    if weekly_plan_path is not None:
        extra_inputs = [*extra_inputs, weekly_plan_path]
    prior_minutes_path = prior_minutes.input_file(session.session_dir)
    if prior_selection is None and choice and choice.excerpts and prior_minutes_path.is_file():
        extra_inputs = [*extra_inputs, prior_minutes_path]
    if search_status:
        status_path = session.session_dir / "inputs" / "search-status.md"
        status_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(status_path, search_status, refuse_symlink=True)
        extra_inputs = [*extra_inputs, status_path]
    author_inputs = [*extra_inputs, mcp_reference_path] if mcp_reference_path else list(extra_inputs)
    runner = runner_for(choice, authoring_runner) if choice else None
    authoring_argv: list[str] = []
    build_argv = build_claude_authoring_argv if choice and choice.id == "opus" else build_authoring_argv

    def build_author_inputs():
        authoring_argv[:] = build_argv(
            bundle_path, doc_profile, meeting_meta, session.session_dir,
            extra_inputs=tuple(author_inputs),
        )

    def select_author_inputs():
        assert prior_selection is not None
        with prior_selection.locked():
            if write_gate and (reason := write_gate()):
                return reason
            if path := prior_selection.select():
                author_inputs.append(path)
            build_author_inputs()
        return None

    if prior_selection is None and not (choice and choice.tools is not None and isinstance(runner, TextRunner)):
        build_author_inputs()
    skill_version = skill_version_digest()

    # 7. 회의록 작성 실행: 스킬이 쓴 파일을 회수해 검증·판본 등록한다.
    #    stdout 텍스트만으로는 판본을 저장하지 않는다 (결함 5).
    #    실행 시작 직전에 질문 파일을 빈 목록으로 초기화한다 — 이전 라운드
    #    질문이 새 질문으로 오인되는 것을 막는다.
    _reset_pending_questions(session.session_dir)
    # Capture every preserved version before the runner, including non-current ones.
    authoring_base_version = next_minutes_version(session.session_dir / "minutes") - 1
    admit = None
    if choice is None:
        reason = refusal(session.session_dir.parent, session.author_model, account_id)
        needs_confirmation.append(reason)
        run_res = {"ok": False, "error": reason, "skipped": True}
    elif runner is None:
        needs_confirmation.append("작성 실행기 미연결 — argv 계약까지만 준비됨 (실행 없음)")
        run_res = {"ok": False, "error": "author_skipped", "skipped": True}
    elif isinstance(runner, TextRunner):
        if extra_inputs and text_authoring.skips_attachments(session, choice):
            needs_confirmation.append(text_authoring.SKIPPED_ATTACHMENTS)
        basis = text_authoring.basis(session)
        run_res = call_paid_model(
            runner.draft, bundle_path, meeting_meta, session.session_dir,
            **text_authoring.inputs(session, should_cancel, choice), should_cancel=should_cancel,
            still_on=choice.still_on,
        )
        admit = partial(text_authoring.admit, session, basis)
    else:
        run_res = call_paid_model(
            runner.run, authoring_argv, bundle_path, doc_profile,
            should_cancel=should_cancel, before_call=select_author_inputs if prior_selection else write_gate,
            still_on=choice.still_on,
        )
    collected = _collect_authoring_result(
        session=session,
        run_res=run_res,
        doc_profile=doc_profile,
        meeting_date=effective_meeting_date,
        needs_confirmation=needs_confirmation,
        skill_version=skill_version,
        transcript_reused=False,
        resumed_from_answer=False,
        runner=runner,
        meeting_meta=meeting_meta,
        extra_inputs=tuple(author_inputs),
        should_cancel=should_cancel,
        prior_version=authoring_base_version,
        rebuild_inputs=rebuild_inputs,
        mcp_project=mcp_project,
        choice=choice,
        admit=admit,
        gate=gate,
        write_gate=write_gate,
        prior_selection=prior_selection,
    )
    minutes_records = collected["minutes_records"]
    validation_errors = collected["validation_errors"]
    author_error = collected["author_error"]
    report_text = collected["report_text"]
    questions = collected["questions"]
    opencode_session_id = collected["opencode_session"]
    output_files = collected["output_files"]
    review_stage = collected["review_stage"]

    # 취소 중단: 판본 등록·세션 메타 갱신 없이 최소 결과만 돌려준다.
    # 호출부(run_minutes_job)의 취소 가드가 result 덮어쓰기·대화 기록을 막는다.
    if collected.get("aborted"):
        return {
            "session_id": session.session_id,
            "aborted": True,
            "ok": False,
            "error": author_error or "사용자 취소",
            "author_error": author_error or "사용자 취소",
            "opencode_session": opencode_session_id,
            "minutes_versions": [r["version"] for r in minutes_records],
            "report_text": "",
            "questions": [],
            "review_stage": "failed",
            "mode": "dry-run" if dry_run else "live",
        }

    current_version = collected["current_version"]
    integration_result = {
        "session_id": session.session_id,
        "bundle_path": str(bundle_path.resolve()),
        "bundle_sha256": sha256_text(bundle_content) if bundle_content else "",
        "canonical_raw_path": str(raw_bundle_path),
        "canonical_wiki_path": str(wiki_minutes_path),
        "canonical_written": canonical_written,
        "write_canonical_requested": write_canonical,
        "authoring_argv": authoring_argv,
        "authoring_argv_display": " ".join(f"'{a}'" if " " in a else a for a in authoring_argv),
        "doc_profile": doc_profile,
        "needs_confirmation": needs_confirmation,
        "attachment_notices": attachment_notices,
        "meeting_date": effective_meeting_date,
        "created_at": session.created_at.isoformat(),
        # 결함 5: 본문(파일 회수)과 보고(Side-channel) 분리 — 구 minutes_text 단일 필드 금지
        "minutes_versions": [r["version"] for r in minutes_records],
        "minutes_files": [
            {"version": r["version"], "files": r.get("files", []), "stage": r.get("stage")}
            for r in minutes_records
        ],
        "minutes_version": current_version,
        # Keep the attempt's baseline separate from the preserved current pointer.
        "authoring_base_version": authoring_base_version,
        "minutes_sha256": next(
            (r["sha256"] for r in minutes_records if r["version"] == current_version), None
        ),
        "minutes_stage": next(
            (r.get("stage") for r in minutes_records if r["version"] == current_version),
            review_stage,
        ),
        "review": collected["review"],
        "unfinished_notices": collected["unfinished_notices"],
        "reference_sources": collected["reference_sources"],
        "report_text": report_text,
        "questions": questions,
        "opencode_session": opencode_session_id,
        "validation_errors": validation_errors,
        "author_error": author_error,
        "review_stage": review_stage,
        "mode": "dry-run" if dry_run else "live",
    }
    if mcp_project is not None:
        integration_result["mcp_project"] = mcp_project
    if collected.get("inputs_refused"):
        integration_result["inputs_refused"] = True
    if review_stage == "awaiting_answer":
        # 답변 재개용 보류 정보: 같은 실행 세션으로 이어간다 (결함 4)
        integration_result["pending_resume"] = {
            "opencode_session": opencode_session_id,
            "profile": doc_profile,
            "meeting_meta": meeting_meta,
            "rebuild_inputs": rebuild_inputs,
            "extra_inputs": [str(p) for p in extra_inputs],
        }

    # 세션 메타데이터 업데이트 (원자 저장). dry-run은 이 함수에 도달하지 않는다.
    session.pipeline_bundle_path = str(bundle_path.resolve())
    session.canonical_raw_path = str(raw_bundle_path)
    session.canonical_wiki_path = str(wiki_minutes_path)
    session.canonical_written = canonical_written
    session.doc_profile = doc_profile
    session.review_stage = review_stage
    if current_version or not collected.get("inputs_refused"):
        if current_version:
            session.minutes_current_version = current_version
        session.pending_questions = questions
        session.pending_questions_version = current_version if questions else None
        session.last_report_text = report_text[:4000]
        if current_version and not validation_errors and not collected.get("inputs_refused"):
            session.sync_inferred_title()
    session._save_metadata(preserve_index=bool(collected.get("inputs_refused")))

    return integration_result


# 작성 단계 실패의 다음 조치(#220). 전사는 이미 저장돼 있으니 다시 전사하지 않는다.
AUTHORING_RETRY_HINT = " — 전사는 저장돼 있습니다. 「다시 작성」을 누르면 전사를 그대로 쓰고 회의록만 다시 씁니다(「다시 전사」는 필요 없습니다)."


def _session_extra_inputs(
    session: RecordingSession,
    *,
    extraction_notices: Optional[List[str]] = None,
) -> List[Path]:
    extras: List[Path] = []
    try:
        if session.memo_raw_path.is_file() and is_session_file(session.memo_raw_path, session.session_dir):
            try:
                memo = read_session_text(session.memo_raw_path, encoding="utf-8").rstrip()
                bundle = read_session_text(session.bundle_path, encoding="utf-8")
                bundled = bool(memo) and f"### 자유 메모 원문 (`inputs/memo_raw.txt`)\n\n{memo}\n" in bundle
            except (OSError, UnicodeDecodeError):
                bundled = False
            # 번들에 실린 메모를 별도 첨부로 중복 주입하지 않는다.
            if not bundled:
                extras.append(session.session_dir.resolve() / "inputs" / session.memo_raw_path.name)
        if session.attachments_dir.is_dir():
            for child in sorted(session.attachments_dir.iterdir()):
                # Everything committed here came through save_attachment_stream
                # (#196): names cannot prove an incomplete upload.
                if child.is_file():
                    if child.suffix.lower() in RECORDING_SUFFIXES:
                        if extraction_notices is not None:
                            extraction_notices.append(f"첨부 {child.name}은 녹음 파일이라 작성 AI에 보내지 않았습니다.")
                        continue
                    if not is_session_file(child, session.session_dir):
                        if extraction_notices is not None:
                            extraction_notices.append(
                                f"첨부 {child.name} 확인 필요: 다른 곳을 가리키는 연결 파일이라 쓰지 않았습니다. "
                                "파일을 다시 올려 주세요.")
                        continue
                    served = _attachment_for_model(session, child)
                    if not is_session_file(served, session.session_dir):
                        continue
                    extras.append(served)
                    if (
                        extraction_notices is not None
                        and child.suffix.lower() in OFFICE_TEXT_SUFFIXES
                        and served == child.resolve()
                    ):
                        extraction_notices.append(
                            f"첨부 {child.name} 확인 필요: 글자를 읽지 못해 원본 파일을 전달했습니다. "
                            "회의록에 빠진 내용이 없는지 확인하고, 직접 수정해 저장해 주세요."
                        )
    except OSError:
        pass
    return extras


# 작성 모델이 읽지 못하는 문서 첨부(#220). 글자만 뽑은 사본을 대신 넘긴다.
OFFICE_TEXT_SUFFIXES = (".hwpx", ".docx", ".pptx")


def _attachment_cache_head(name: str) -> str:
    """Versioned prefix: reject legacy caches regardless of document content.

    Only the atomic writer emits this version. A legacy body may contain the
    closing marker, so that marker alone cannot establish a complete write.
    """
    return f"[첨부 {name}에서 글자만 뽑은 사본 (v3)"


def _attachment_cache_tail(name: str) -> str:
    """Closing marker for basic format validation, also allowed in the body.

    The versioned header invalidates legacy caches; atomic replacement keeps
    newly generated caches complete even when the document includes this text.
    """
    return f"[첨부 {name} 사본 끝]"


def _read_valid_attachment_cache(out: Path, head: str, tail: str) -> bool:
    """True when the cache file is complete enough to serve.

    A crash mid-write used to leave a torn file with a newer mtime than the
    original, which the mtime check then trusted forever (#579). Refuse
    undecodable content and anything that is not a full write of the format
    below (versioned header, blank line, non-empty body, closing marker line);
    empty extracts are never cached, so a missing body means a torn write.
    """
    try:
        content = read_session_text(out, encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    end = f"\n{tail}\n"
    if not (content.startswith(head) and content.endswith(end) and "\n\n" in content):
        return False
    return bool(content.split("\n\n", 1)[1][: -len(end)].strip())


def _attachment_for_model(session: RecordingSession, path: Path) -> Path:
    """Return office attachment text under inputs/attachment_text for the model.

    Reuse only fresh, validated, versioned caches. Re-extract all unversioned
    caches once, even if their body happens to end with the closing marker.
    Write replacements atomically and fall back to the original on failure.
    """
    listed = session.session_dir.resolve() / path.relative_to(session.session_dir)
    if path.suffix.lower() not in OFFICE_TEXT_SUFFIXES:
        return listed
    out = session.inputs_dir / "attachment_text" / f"{path.name}.txt"
    head = _attachment_cache_head(path.name)
    tail = _attachment_cache_tail(path.name)
    try:
        if out.is_file() and out.stat().st_mtime >= path.stat().st_mtime \
                and _read_valid_attachment_cache(out, head, tail):
            return out.resolve()
        text = minutes_context.extract_office_text(path)
        if not text.strip():
            return listed
        atomic_write_bytes(out, f"{head} — 서식·그림 제외]\n\n{text}\n{tail}\n".encode("utf-8"))
        return out.resolve()
    except OSError:
        return listed


def _reset_pending_questions(session_dir: Path, *, binding: dict | None = None) -> None:
    """작성·재개 실행 시작 직전에 확인 질문 파일을 빈 목록으로 초기화한다.

    이전 라운드 질문이 남아 새 질문으로 오인되는 것을 막는다. 실패해도
    잡 진행을 막지 않는다.
    """
    try:
        if binding is None:
            atomic_write_json(Path(session_dir) / PENDING_QUESTIONS_FILENAME, {"questions": []})
            return
        with MinutesArtifacts(session_dir) as artifacts:
            if artifacts.owns_minutes(binding):
                artifacts.write(("minutes",), Path(PENDING_QUESTIONS_FILENAME).name, _artifact_json({"questions": []}))
                artifacts.commit()
    except OSError:
        pass


def _attach_trace_summary(
    session_dir: Path, version: int, key: str, result: Dict[str, Any]
) -> None:
    """판본 meta·index에 실행 기록 요약을 붙인다 (원문 출력 제외, 경로 목록 포함)."""
    summary = {
        k: result.get(k)
        for k in (
            "opencode_session_id", "model", "cost", "tokens_input",
            "tokens_output", "reads", "commands", "writes",
            "outside_writes", "md_path", "raw_path", "trace_export_error",
        )
    }
    try:
        with MinutesArtifacts(session_dir) as artifacts:
            parts = ("minutes", f"v{int(version)}")
            meta = json.loads(artifacts.read(parts, "meta.json"))
            index = json.loads(artifacts.read(("minutes",), "index.json"))
            if not isinstance(meta, dict) or not isinstance(index, dict):
                return
            trace = meta.get("trace")
            if not isinstance(trace, dict):
                trace = {}
                meta["trace"] = trace
            trace[key] = summary
            for ver in (index.get("versions") or []):
                if isinstance(ver, dict) and int(ver.get("version", 0)) == int(version):
                    ver_trace = ver.get("trace")
                    if not isinstance(ver_trace, dict):
                        ver_trace = {}
                        ver["trace"] = ver_trace
                    ver_trace[key] = summary
                    break
            artifacts.write(parts, "meta.json", _artifact_json(meta))
            artifacts.write(("minutes",), "index.json", _artifact_json(index))
            artifacts.commit()
    except (OSError, ValueError, TypeError):
        pass


def _export_authoring_traces(
    session: RecordingSession,
    author_version: Optional[int],
    author_sid: Optional[str],
    review_version: Optional[int],
    review_sid: Optional[str],
    needs_confirmation: List[str],
) -> None:
    """작성·검토 실행 기록을 판본 폴더에 저장한다.

    `minutes/v{N}/trace/author.*`, 검토본 판본 폴더에 `review.*`를 둔다.
    판본 meta의 `trace`에 `actual_author`·`actual_review` 요약을 넣는다.
    `outside_writes`가 있으면 `needs_confirmation`에 더한다. 내보내기
    실패는 작업 실패가 아니다 (`trace_export_error`만 기록).
    """
    if config.export_opencode_session is None:
        return
    session_dir = Path(session.session_dir)
    minutes_dir = session_dir / "minutes"
    outside: List[str] = []
    jobs: List[Tuple[Optional[int], Optional[str], str, str]] = [
        (author_version, author_sid, "actual_author", "author"),
        (review_version, review_sid, "actual_review", "review"),
    ]
    for version, sid, key, label in jobs:
        if not version or not sid:
            continue
        try:
            result = config.export_opencode_session(
                str(sid), minutes_dir / f"v{int(version)}" / "trace",
                label, session_dir,
            )
        except Exception as exc:
            result = {"trace_export_error": f"{type(exc).__name__}: {public_error(exc)}"}
        _attach_trace_summary(session_dir, int(version), key, result)
        for path in (result.get("outside_writes") or []):
            if isinstance(path, str) and path not in outside:
                outside.append(path)
    if outside:
        needs_confirmation.append(f"세션 폴더 밖 쓰기 감지: {len(outside)}건")


def _harvest_glossary_for_records(session: Any, minutes_records: List[Dict[str, Any]],
                                    answers: Any = None) -> Dict[str, Any]:
    """답변 재개 판본의 glossary_learned.json을 단어집에 학습시킨다. 절대 예외를 내지 않는다.

    `answers`는 사용자가 실제로 답한 글(문자열 목록 또는 answer·text 키 dict 목록).
    모델 제안 중 답변 글에 표준어가 독립된 용어로 있는 것만 확정된다(#192).
    반환: {"learned": n, "versions": [...], "errors": [...]}.
    """
    result: Dict[str, Any] = {"learned": 0, "versions": [], "errors": []}
    try:
        records = list(minutes_records or [])
    except TypeError:
        return result
    try:
        session_dir = getattr(session, "session_dir", None)
        session_id = getattr(session, "session_id", "") or ""
    except Exception:
        return result
    total = 0
    for rec in records:
        try:
            version = int((rec or {}).get("version") or 0)
        except (TypeError, ValueError):
            continue
        if version <= 0:
            continue
        result["versions"].append(version)
        try:
            # 답이 없으면 3인자 호출을 유지한다(기존 호출자·모의와 같은 모양).
            if answers:
                rep = harvest_glossary_learned(session_dir, version, session_id,
                                               answers=answers)
            else:
                rep = harvest_glossary_learned(session_dir, version, session_id)
        except Exception as exc:
            result["errors"].append(f"v{version}: {public_error(exc)}")
            continue
        if not isinstance(rep, dict):
            continue
        try:
            total += int(rep.get("learned") or 0)
        except (TypeError, ValueError):
            pass
        err = rep.get("error")
        if err:
            result["errors"].append(f"v{version}: {err}")
    result["learned"] = total
    if total > 0:
        try:
            append_chat_message(
                session_dir, role="system", kind="stage",
                text=f"단어집에 표기 {total}건 학습",
            )
        except Exception:
            pass
    return result


def _apply_ai_info(
    session: Any, files: List[Dict[str, Any]], rebuild_inputs: Optional[Dict[str, Any]],
    *, keep_project: bool = False, **kw: Any,
) -> tuple[list, dict]:
    if not files or not hasattr(session, "info_changes"):
        return [], {}
    from realminute.meeting_info import INFO_FIELDS, apply_ai_info_updates

    effective_inputs = {}

    def on_rendered(version: int, fields: set[str]) -> None:
        current = stored_info_tokens(session)
        updates = {key: current[key] for field in fields for key in info_keys(field)}
        effective_inputs[version] = amend_rebuild_inputs(rebuild_inputs, updates)

    try:
        with session._lock:
            expected = (rebuild_inputs or {}).get("meeting_info") or {}
            current = stored_info_tokens(session)
            blocked = {
                field for field in INFO_FIELDS
                if any(key in expected and expected[key] != current[key] for key in info_keys(field))
            }
            if keep_project:
                blocked.add("project")
            changes = apply_ai_info_updates(
                session, files, blocked_fields=blocked, on_rendered=on_rendered, **kw,
            )
    except Exception:
        log.warning("info_update harvest failed for %s", getattr(session, "session_id", "?"), exc_info=True)
        changes = []
    return changes, effective_inputs


def _info_meta_refresh(meeting_meta: Optional[Dict[str, Any]], changes: list) -> Dict[str, Any]:
    meta = dict(meeting_meta or {})
    for change in changes:
        field = change["field"]
        if field in ("title", "project", "meeting_date", "meeting_time", "venue", "agenda"):
            meta[field] = change["after"]
        if field == "project":
            meta.update(project_source="etc" if change["after"] else "", project_id="")
    return meta


def judge_unfinished(session: Any, files: List[Dict[str, Any]], cause: str,
                     *, current_version: int | None = None) -> Tuple[bool, str]:
    current = getattr(session, "minutes_current_version", None)
    if not current and current_version is None:
        current_version = _load_minutes_index(Path(session.session_dir) / "minutes").get("current_version")
    keep_current = bool(current or current_version)
    versions = "·".join(f"v{v}" for v in sorted({int(f["version"]) for f in files if f.get("kind") == "main"}))
    notice = f"{user_facing_error(cause)} — {versions} 회의록이 끝까지 쓰였는지 확인 필요."
    if keep_current:
        notice += " 판본 목록에만 남기고 지금 회의록으로 쓰지 않았습니다."
    return keep_current, notice


def _wrote_minutes(files: List[Dict[str, Any]]) -> bool:
    return any(f.get("kind") == "main" for f in files)


def _reference_sources(choice: Optional[Choice], session: RecordingSession,
                       base_version: Optional[int]) -> Optional[bool]:
    if choice and choice.may_send_sourced_text:
        return True
    if base_version:
        return version_reference_sources(Path(session.session_dir) / "minutes", base_version)
    return False if choice and choice.tools is not None else None


def _collect_authoring_result(
    session: RecordingSession,
    run_res: Dict[str, Any],
    doc_profile: Dict[str, str],
    meeting_date: Optional[str],
    needs_confirmation: List[str],
    skill_version: str,
    transcript_reused: bool,
    resumed_from_answer: bool,
    questions_asked: bool = False,
    runner: Any = None,
    meeting_meta: Optional[Dict[str, Any]] = None,
    extra_inputs: Tuple[Path, ...] = (),
    should_cancel: Optional[Callable[[], bool]] = None,
    prior_version: Optional[int] = None,
    rebuild_inputs: Optional[Dict[str, Any]] = None,
    mcp_project: list[str] | None = None,
    *,
    choice: Optional[Choice],
    base_version: Optional[int] = None,
    admit: Optional[Callable[[], Any]] = None,
    gate: Optional[Callable[[], Optional[str]]] = None,
    write_gate: Optional[Callable[[], Optional[str]]] = None,
    prior_selection: prior_minutes.Selection | None = None,
) -> Dict[str, Any]:
    """작성 실행 결과를 파일 회수 기준으로 정리한다 (공통 경로).

    - 끝난 실행의 산출 파일이 있으면 질문 유무와 상관없이 판본 등록 → 검토 패스를
      진행한다. 검토가 끝난 뒤 질문을 읽되, 답변 재개 뒤에는 다시 묻지 않고
      남은 미확인 사항을 판본에 보존한다.
    - 산출 파일이 없고 질문이 있으면 판본 없이 `awaiting_answer`.
    - 산출 파일이 없을 때만 질문 1라운드 상한을 적용한다: 재개 뒤 질문을
      버리고 `needs_confirmation`에 적는다.
    - 산출 파일이 없으면 실패 — stdout 텍스트만으로 판본을 저장하지 않는다.
    - 검토 실패는 작업 실패가 아니다 — 작성본이 현재 판본으로 남는다.
    최초 실행·답변 재개·수정 요청이 같은 정리 경로를 쓴다.
    """
    staged = mcp_project is not None or prior_selection is not None

    def blank() -> Dict[str, Any]:
        return {
            "minutes_records": [],
            "validation_errors": [],
            "author_error": None,
            "report_text": "",
            "questions": [],
            "opencode_session": None,
            "output_files": [],
            "review_stage": "failed",
            "current_version": None,
            "review": _empty_review_result(),
            "unfinished_notices": [],
            "reference_sources": None,
        }

    def refused(result: Dict[str, Any]) -> Dict[str, Any]:
        out = blank()
        out["author_error"] = str(result.get("error") or "작성 실행 실패")
        out["inputs_refused"] = True
        return out

    collected = blank()
    if run_res.get("inputs_refused"):
        return refused(run_res)
    collected["reference_sources"] = _reference_sources(choice, session, base_version)
    if run_res.get("skipped"):
        collected["review_stage"] = "author_skipped"
        return collected
    # 취소 중단 결과는 판본 등록·검토 패스로 이어가지 않는다 (2026-09-16).
    # 스킬이 파일을 써 두었어도 등록(=index 반영)은 반환 뒤 연결부가 하므로
    # 여기서 멈추면 current_version이 그대로 남는다.
    if (isinstance(run_res, dict) and run_res.get("aborted")) or (staged and should_cancel and should_cancel()):
        collected["author_error"] = str(run_res.get("error") or "사용자 취소")
        collected["opencode_session"] = run_res.get("opencode_session")
        collected["aborted"] = True
        return collected

    def turned_off(result: Dict[str, Any]) -> Dict[str, Any]:
        _reset_pending_questions(session.session_dir)
        collected.update(report_text="", questions=[], author_error=str(result["error"]))
        return collected

    if run_res.get("turned_off"):
        return turned_off(run_res)
    collected["report_text"] = str(
        run_res.get("report_text") or run_res.get("minutes_text") or ""
    )
    collected["questions"] = list(run_res.get("questions") or [])
    collected["opencode_session"] = run_res.get("opencode_session")
    if run_res.get("read_notice"):
        collected["unfinished_notices"].append(run_res["read_notice"])
    # 이미 등록된 판본(current_version 이하)은 이번 실행의 산출물이
    # 아니다. 이걸 거르지 않으면 에이전트가 아무것도 쓰지 않고 끝나도 옛 판본을
    # 회수해 정상 종료(review_pending)처럼 보인다.
    if prior_version is None:
        prior_version = int(getattr(session, "minutes_current_version", None) or 0)

    def _only_new(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for item in files:
            try:
                version = int(item.get("version") or 0)
            except (TypeError, ValueError):
                version = 0
            if version > prior_version:
                kept.append(item)
        return kept

    reported_only = getattr(runner, "reported_only", False)
    if reported_only and not run_res.get("ok"):
        collected.update(report_text="", author_error=str(run_res.get("error") or "작성 실행 실패"))
        return collected
    if not run_res.get("ok"):
        error = str(run_res.get("error", "작성 실행 실패"))
        asked = [] if resumed_from_answer else read_pending_questions(session.session_dir)
        collected.update(report_text="", questions=asked)
        if not asked and not _wrote_minutes(_only_new(collect_minutes_outputs(session.session_dir))):
            collected["author_error"] = error
            return collected
        run_res = {**run_res, "exit_warning": error}

    output_files = _only_new(list(run_res.get("output_files") or []))
    if not output_files:
        output_files = _only_new(collect_minutes_outputs(session.session_dir))
    continue_error = None
    if not output_files and not collected["questions"]:
        # 2026-10-13: 작성 모델이 파일 없이 턴을 끝내는 일이 있다. 같은 실행
        # 세션에 한 번만 이어 보낸다(세션을 못 잇는 실행기는 건너뛴다).
        continue_unwritten = getattr(runner, "continue_unwritten", None)
        if callable(continue_unwritten) and collected["opencode_session"]:
            retry = call_paid_model(
                continue_unwritten, Path(session.bundle_path), doc_profile, meeting_meta or {},
                collected["opencode_session"], extra_inputs=tuple(extra_inputs),
                should_cancel=should_cancel, before_call=(
                    lambda: prior_selection.before_call() or (write_gate() if write_gate else None)
                ) if prior_selection else write_gate,
                still_on=choice.still_on if choice else None,
            )
            if retry.get("inputs_refused"):
                return refused(retry)
            if retry.get("aborted"):
                collected["author_error"] = str(retry.get("error") or "사용자 취소")
                collected["aborted"] = True
                return collected
            if retry.get("turned_off"):
                return turned_off(retry)
            output_files = _only_new(collect_minutes_outputs(session.session_dir))
            if retry.get("ok"):
                collected["report_text"] = str(retry.get("report_text") or "")
                collected["questions"] = list(retry.get("questions") or [])
                collected["opencode_session"] = (
                    retry.get("opencode_session") or collected["opencode_session"]
                )
                run_res = retry
            elif _wrote_minutes(output_files):
                collected["report_text"] = ""
                run_res = {**retry, "exit_warning": str(retry.get("error") or "이어쓰기 실패")}
            else:
                continue_error = str(retry.get("error") or "이어쓰기 실패")
    collected["output_files"] = output_files
    unfinished = str(run_res.get("exit_warning") or "")
    if not output_files:
        if unfinished:
            needs_confirmation.append(unfinished)
        # 산출 파일 없음: 질문이 있으면 판본 없이 답변 대기, 재개 뒤 질문은
        # 1라운드 상한으로 needs_confirmation에 적는다 (산출 없는 경우에만).
        if collected["questions"] and resumed_from_answer:
            needs_confirmation.append(
                "재개 후 추가 질문(미응답 종결): "
                + "; ".join(str(q.get("question", ""))[:120] for q in collected["questions"][:5])
            )
            collected["questions"] = []
        if collected["questions"]:
            collected["review_stage"] = "awaiting_answer"
            return collected
        log.warning("authoring left no output files (report %d, stderr %d characters)",
                    len(collected["report_text"]), len(run_res.get("stderr_tail") or ""))
        collected["author_error"] = (
            "스킬 산출 파일 없음 — stdout 텍스트만으로 판본을 저장하지 않음"
            + (f" (이어쓰기 실패: {continue_error[:200]})" if continue_error else "")
            + AUTHORING_RETRY_HINT
        )
        return collected
    fresh_files = [] if reported_only else _only_new(collect_minutes_outputs(session.session_dir))
    if fresh_files:
        output_files = fresh_files
        collected["output_files"] = output_files
    if unfinished:
        keep_current, notice = judge_unfinished(session, output_files, unfinished)
        if keep_current:
            collected["minutes_records"] = register_skill_outputs(
                session.session_dir, output_files, doc_profile, meeting_date,
                [*needs_confirmation, notice],
                {"reference_sources": collected["reference_sources"]}, keep_current=True,
            )
            collected["author_error"] = unfinished
            if collected["minutes_records"]:
                collected["author_error"] = notice
                collected["unfinished_notices"].append(notice)
            collected["questions"] = []
            _reset_pending_questions(session.session_dir)
            return collected
        collected["unfinished_notices"].append(notice)
        needs_confirmation.append(notice)
    # 회의 정보 정정(info_update.json): 판본의 해시가 기록되기 전에 받아 같은 파일의 머리글에 반영한다.
    with admit() if admit else nullcontext(True) as unchanged, \
            session._lock if staged else nullcontext():
        if not unchanged:
            collected.update(report_text="", questions=[], output_files=[], author_error=text_authoring.CHANGED)
            return collected
        if (staged or admit) and should_cancel and should_cancel():
            collected.update(aborted=True, author_error="사용자 취소")
            return collected
        changes, effective_inputs = _apply_ai_info(
            session, output_files, rebuild_inputs,
            keep_project=staged,
            auto_title=(meeting_meta or {}).get("title_source") != "explicit",
        )
        if changes:
            meeting_meta = _info_meta_refresh(meeting_meta, changes)
            meeting_date = meeting_meta.get("meeting_date") or meeting_date
        trace = _build_execution_trace(
            session=session,
            bundle_path=session.bundle_path,
            skill_version=skill_version,
            transcript_reused=transcript_reused,
            questions_asked=questions_asked,
            resumed_from_answer=resumed_from_answer,
        )
        if rebuild_inputs:
            trace["rebuild_inputs"] = rebuild_inputs
        trace["reference_sources"] = collected["reference_sources"]
        minutes_records = register_skill_outputs(
            session.session_dir, output_files, doc_profile,
            meeting_date, needs_confirmation, trace,
            expected_title=str((meeting_meta or {}).get("title") or ""),
            auto_title=(meeting_meta or {}).get("title_source") != "explicit",
            rebuild_inputs_by_version=effective_inputs,
            response_share_brief=run_res.get("response_share_brief"),
        )
    if not minutes_records:
        collected["author_error"] = "스킬 산출 파일 등록 실패 (판본 구조 확인 필요)"
        return collected
    if resumed_from_answer and not staged:
        try:
            confirmed = (meeting_meta or {}).get("confirmed_answers") or []
            answer_texts = [str(a.get("answer") or "")
                            for a in confirmed if isinstance(a, dict)]
        except Exception:
            answer_texts = []
        try:
            collected["glossary_learned"] = _harvest_glossary_for_records(
                session, minutes_records, answers=answer_texts)
        except Exception:
            collected["glossary_learned"] = {"learned": 0, "versions": [], "errors": []}
    review_out = _run_review_pass(
        session=session,
        runner=runner,
        minutes_records=minutes_records,
        doc_profile=doc_profile,
        meeting_meta=meeting_meta or {},
        extra_inputs=tuple(extra_inputs),
        meeting_date=meeting_date,
        needs_confirmation=needs_confirmation,
        base_trace=trace,
        should_cancel=should_cancel,
        mcp_project=mcp_project,
        choice=choice,
        gate=gate,
        prior_selection=prior_selection,
    )
    collected["unfinished_notices"] += [
        notice for notice in review_out.get("notices") or [] if notice not in collected["unfinished_notices"]]
    if review_out.get("aborted"):
        collected["minutes_records"] = minutes_records + review_out["records"]
        collected["aborted"] = True
        return collected
    collected["review"] = review_out["review"]
    author_versions = {int(r["version"]) for r in minutes_records}
    review_versions = {int(r["version"]) for r in review_out["records"]}
    by_version: Dict[int, Dict[str, Any]] = {int(r["version"]): r for r in minutes_records}
    for rec in review_out["records"]:
        by_version[int(rec["version"])] = rec
    minutes_records = [by_version[v] for v in sorted(by_version)]
    collected["minutes_records"] = minutes_records
    current_version = review_out["review"].get("current_version") or review_out.get("current_version") or max(by_version)
    collected["current_version"] = current_version
    current_record = by_version[current_version]
    collected["validation_errors"] = list(current_record.get("validation_errors", []))
    collected["review_stage"] = (
        "review_pending" if current_record.get("stage") == "review_pending" else "validation_failed"
    )
    if review_out.get("inputs_refused"):
        if resumed_from_answer:
            collected["questions"] = []
        collected["author_error"] = review_out["review"].get("error")
        collected["inputs_refused"] = True
        return collected
    # 실행 기록 내보내기: 작성 뒤·검토 뒤 각각 판본 폴더에 저장한다.
    # 실패는 작업 실패가 아니다.
    if not staged:
        _export_authoring_traces(
            session,
            max(author_versions) if author_versions else None,
            collected["opencode_session"],
            max(review_versions) if review_versions else None,
            review_out["review"].get("opencode_session"),
            needs_confirmation,
        )
    # 검토 뒤 질문 파일을 다시 읽는다 — 판본+질문 동시 노출의 기준이다.
    reviewed_questions = read_declared_pending_questions(session.session_dir)
    if resumed_from_answer:
        # 답변 후에는 남은 불확실성을 판본에 두고 질문 라운드를 끝낸다.
        # 검토 실행기가 질문 파일을 다시 써도 사용자에게 재질문하지 않는다.
        _reset_pending_questions(session.session_dir)
        reviewed_questions = []
        collected["questions"] = []
    if reviewed_questions:
        collected["questions"] = reviewed_questions
        collected["review_stage"] = "awaiting_answer"
        return collected
    if reviewed_questions == [] and current_version in review_versions:
        collected["questions"] = []
    return collected


def _empty_review_result() -> Dict[str, Any]:
    return {
        "ran": False, "of_version": None, "version": None, "current_version": None,
        "model": None, "changed": None, "report_text": "", "error": None,
        "argv_display": None,
    }


def _harvest_review_changes(session: Any, output_files: List[Dict[str, Any]]) -> Optional[List[Dict[str, str]]]:
    """The reviewer's review_changes.json for the reviewed version, cleaned. None when absent or bad."""
    try:
        version = max(int(f.get("version", 0)) for f in output_files)
        with MinutesArtifacts(session.session_dir) as artifacts:
            changes = read_review_changes(artifacts, ("minutes", f"v{version}"))
            artifacts.commit()
        return changes
    except Exception:
        log.warning("review_changes harvest failed for %s", getattr(session, "session_id", "?"), exc_info=True)
        return None


def review_meeting_meta(source: Dict[str, Any], meeting_meta: Dict[str, Any]) -> Dict[str, Any]:
    """The review keeps a purpose the user chose for the source version. A manual "unknown" is
    not a choice, so the review classifies again as with auto."""
    purpose = clean_purpose(source.get("meeting_purpose"))
    if source.get("meeting_purpose_mode") == "manual" and purpose not in (None, "auto"):
        return dict(meeting_meta, meeting_purpose=purpose)
    return meeting_meta


def _run_review_pass(
    session: RecordingSession,
    runner: Any,
    minutes_records: List[Dict[str, Any]],
    doc_profile: Dict[str, str],
    meeting_meta: Dict[str, Any],
    extra_inputs: Tuple[Path, ...],
    meeting_date: Optional[str],
    needs_confirmation: List[str],
    base_trace: Dict[str, Any],
    should_cancel: Optional[Callable[[], bool]] = None,
    mcp_project: list[str] | None = None,
    *,
    choice: Optional[Choice],
    gate: Optional[Callable[[], Optional[str]]] = None,
    fallback_gate: Optional[Callable[[], Optional[str]]] = None,
    prior_selection: prior_minutes.Selection | None = None,
    source_gate: Optional[Callable[[], Optional[str]]] = None,
) -> Dict[str, Any]:
    """검토·재작성 패스 (SKILL.md 2c). 작성본을 검토 호출에 넘겨 새 판본으로 등록한다.

    - 실행기에 `review`가 없으면(가짜 실행기·미연결) 조용히 건너뛴다.
    - 검토 대상은 이번에 등록된 최고 판본이다. 이미 검토된 판본은 다시 검토하지 않는다.
    """
    staged = mcp_project is not None or prior_selection is not None
    review = _empty_review_result()
    out: Dict[str, Any] = {"review": review, "records": [], "notices": []}
    if choice is None or runner is None or not hasattr(runner, "review") or not minutes_records:
        return out
    source = max(minutes_records, key=lambda r: int(r.get("version", 0)))
    if (source.get("trace") or {}).get("review"):
        review["error"] = f"v{source['version']}은 이미 검토된 판본 — 재검토 생략"
        return out

    def check_inputs(consent=gate):
        reason = ((prior_selection.before_call() if prior_selection else None)
                  or (consent() if consent else None)
                  or (source_gate() if source_gate else None))
        if reason and source_gate:
            out["inputs_refused"] = True
            review["error"] = reason
        return reason

    refused = check_inputs()
    if refused:
        review["error"] = refused
        return out
    review["of_version"] = int(source["version"])
    base_trace = {**base_trace, "reference_sources": _reference_sources(choice, session, int(source["version"]))}
    meeting_meta = review_meeting_meta(source, meeting_meta)
    if isinstance(runner, TextRunner):
        review_runner = runner.reviewer or runner
    else:
        review_runner = (build_review_runner(runner, mode=choice.review) if choice.review
                         else build_review_runner(runner))
    # 검토 대조 자료 (2026-09-16 완료조건 방식): 흔적 파일 + 흔적에 적힌 실재
    # 출처를 함께 넘겨 receipt·원문·작성본 3자를 대조하게 한다. 없으면 생략한다.
    review_extras = list(extra_inputs)
    try:
        receipt_path = gate_receipt_path(session.session_dir)
        may_cite = choice.excerpts and choice.legacy_reference_confirmed
        if (may_cite and receipt_path.is_file() and receipt_path not in review_extras
                and is_session_file(receipt_path, session.session_dir)):
            review_extras.append(receipt_path)
        cited = gate_receipt_source_files(
            session.session_dir,
            allowed_folders=review_reference_folders(meeting_meta, session.session_dir),
        ) if may_cite else ()
        for src in cited:
            if src not in review_extras:
                review_extras.append(src)
    except Exception:
        pass

    minutes_dir = Path(session.session_dir) / "minutes"
    first_new = next_minutes_version(minutes_dir)
    current_before_review = _load_minutes_index(minutes_dir)["current_version"] or int(source["version"])

    def refused(res: Dict[str, Any]) -> Dict[str, Any]:
        review["error"] = str(res.get("error") or "검토 실행 실패")
        return {**out, "current_version": current_before_review, "inputs_refused": True}

    def unlisted() -> List[Dict[str, Any]]:
        listed = {v.get("version") for v in _load_minutes_index(minutes_dir)["versions"]}
        return [f for f in collect_minutes_outputs(session.session_dir)
                if f["version"] > int(source["version"]) and f["version"] not in listed]

    def keep_unfinished(cause: str) -> None:
        files = [f for f in unlisted() if f["version"] >= first_new]
        if not _wrote_minutes(files):
            return
        keep_current, notice = judge_unfinished(session, files, f"검토: {cause}")
        records = register_skill_outputs(
            session.session_dir, files, doc_profile, meeting_date, [*needs_confirmation, notice], base_trace,
            keep_current=keep_current,
        )
        if records:
            out["records"] += records
            out["notices"].append(notice)
            review["current_version"] = _load_minutes_index(minutes_dir)["current_version"]

    before_call = check_inputs if source_gate or prior_selection or choice.legacy_reference_confirmed else None
    admit = None
    try:
        if isinstance(review_runner, TextRunner):
            basis = text_authoring.basis(session)
            res = call_paid_model(
                review_runner.review, session.bundle_path, dict(meeting_meta), session.session_dir,
                base_version=int(source["version"]), **text_authoring.inputs(session, should_cancel, choice),
                should_cancel=should_cancel, before_call=before_call,
                still_on=choice.still_on,
            )
            admit = partial(text_authoring.admit, session, basis)
        else:
            res = call_paid_model(
                review_runner.review, session.bundle_path, doc_profile, dict(meeting_meta), source,
                extra_inputs=tuple(review_extras),
                should_cancel=should_cancel, before_call=before_call,
                still_on=choice.still_on,
            )
    except ModelInputsRefused as exc:
        res = {"ok": False, "error": public_error(exc), "inputs_refused": True}
    except Exception as exc:
        res = {"ok": False, "error": f"{type(exc).__name__}: {public_error(exc)}"}
    if res.get("inputs_refused") or out.get("inputs_refused"):
        return refused(res)
    retry = (not choice.review and review_runner is not runner and hasattr(runner, "review")
             and codex_quota_exhausted(res) and not res.get("turned_off"))
    reason = retry and (check_inputs() or (fallback_gate and fallback_gate()))
    if reason and source_gate:
        return refused({"error": reason})
    if retry and not reason:
        quota_error = str(res.get("error") or "")[:300]
        review["fallback_from"] = {"model": res.get("review_model"), "error": quota_error}
        keep_unfinished(quota_error)
        check_fallback_inputs = partial(check_inputs, fallback_gate or gate)

        try:
            if isinstance(runner, TextRunner):
                basis = text_authoring.basis(session)
                res = call_paid_model(
                    runner.review, session.bundle_path, dict(meeting_meta), session.session_dir,
                    base_version=int(source["version"]), **text_authoring.inputs(session, should_cancel, choice),
                    should_cancel=should_cancel,
                    before_call=check_fallback_inputs if source_gate or prior_selection else None,
                    still_on=choice.still_on,
                )
                admit = partial(text_authoring.admit, session, basis)
            else:
                res = call_paid_model(
                    runner.review, session.bundle_path, doc_profile, dict(meeting_meta), source,
                    extra_inputs=tuple(review_extras),
                    should_cancel=should_cancel, before_call=check_fallback_inputs,
                    still_on=choice.still_on,
                )
        except ModelInputsRefused as exc:
            res = {"ok": False, "error": public_error(exc), "inputs_refused": True}
        except Exception as exc:
            res = {"ok": False, "error": f"{type(exc).__name__}: {public_error(exc)}"}
        if res.get("inputs_refused") or out.get("inputs_refused"):
            return refused(res)
        if not res.get("ok"):
            res = {**res, "error": f"codex 사용 한도로 무료 모델 검토를 시도했으나 실패: {res.get('error') or '검토 실행 실패'}"}
    if res.get("aborted") or (staged and should_cancel and should_cancel()):
        return {**out, "aborted": True}
    if res.get("turned_off"):
        review["error"] = str(res["error"])
        return out
    if res.get("read_notice"):
        out["notices"].append(res["read_notice"])
    review["ran"] = True
    review["model"] = res.get("review_model")
    review["opencode_session"] = res.get("opencode_session")
    review["report_text"] = str(res.get("report_text") or "")[:8000]
    argv = res.get("argv")
    if isinstance(argv, list):
        review["argv_display"] = " ".join(f"'{a}'" if " " in a else a for a in argv)
    unfinished = res.get("exit_warning") or (None if res.get("ok") else res.get("error") or "검토 실행 실패")
    if unfinished:
        review["error"] = str(unfinished)
        keep_unfinished(review["error"])
        return out
    reported = {f.get("version") for f in (res.get("output_files") or [])}
    output_files = [f for f in unlisted() if f["version"] in reported]
    rows = {(f["version"], f["sha256"]): f["roster_sha256"] for f in res.get("output_files") or []
            if f.get("name") == "minutes.md" and "roster_sha256" in f}
    for item in output_files:
        key = (item["version"], item["sha256"])
        if item["name"] == "minutes.md" and key in rows:
            item["roster_sha256"] = rows[key]
    if not output_files:
        review["error"] = f"검토본 파일 없음 — 작성본 v{source['version']} 유지"
        return out
    trace = dict(base_trace)
    rebuild_inputs = (source.get("trace") or {}).get("rebuild_inputs") or trace.get("rebuild_inputs")
    if rebuild_inputs:
        trace["rebuild_inputs"] = rebuild_inputs
    with admit() if admit else nullcontext(True) as unchanged, \
            session._lock if staged else nullcontext():
        if not unchanged:
            review["error"] = text_authoring.CHANGED
            return out
        if (staged or admit) and should_cancel and should_cancel():
            return {**out, "aborted": True}
        changes, effective_inputs = _apply_ai_info(
            session, output_files, rebuild_inputs, validate=True,
            keep_project=staged,
            auto_title=meeting_meta.get("title_source") != "explicit",
        )
        if changes:
            meeting_meta = _info_meta_refresh(meeting_meta, changes)
            meeting_date = meeting_meta.get("meeting_date") or meeting_date
        trace["review"] = {
            "of_version": int(source["version"]),
            "model": review["model"],
            "review_skill_version": res.get("review_skill_version"),
            "review_skill_files": res.get("review_skill_files"),
            "report_text": review["report_text"],
            "ignored_questions": res.get("ignored_questions") or [],
        }
        changes = _harvest_review_changes(session, output_files)
        if changes is not None:
            trace["review"]["changes"] = changes
        new_records = [
            r for r in register_skill_outputs(
                session.session_dir, output_files, doc_profile,
                meeting_date, needs_confirmation, trace,
                expected_title=str(meeting_meta.get("title") or ""),
                auto_title=meeting_meta.get("title_source") != "explicit",
                rebuild_inputs_by_version=effective_inputs,
                response_share_brief=res.get("response_share_brief"),
            )
            if int(r.get("version", 0)) > int(source["version"])
        ]
    if not new_records:
        review["error"] = f"검토본 등록 실패 — 작성본 v{source['version']} 유지"
        return out
    reviewed = max(new_records, key=lambda r: int(r.get("version", 0)))
    review["version"] = int(reviewed["version"])
    review["changed"] = reviewed.get("sha256") != source.get("sha256")
    if reviewed.get("stage") != "review_pending" and source.get("stage") != "validation_failed":
        set_current_minutes_version(minutes_dir, current_before_review)
        review["current_version"] = current_before_review
        review["error"] = (
            f"검토본 v{reviewed['version']} 구조 검증 실패 — 지금 회의록 v{current_before_review} 유지: "
            + "; ".join(reviewed.get("validation_errors", [])[:3])
        )
        out["notices"].append(review["error"])
    else:
        review["current_version"] = int(reviewed["version"])
        if not staged:
            review["glossary_tentative"] = _harvest_review_glossary(
                session, int(reviewed["version"])
            )
    out["records"] += new_records
    return out


def _harvest_review_glossary(session: Any, reviewed_version: int) -> Dict[str, Any]:
    """검토본의 glossary_learned.json을 tentative(origin='review')로 학습한다. 절대 예외를 내지 않는다."""
    try:
        rep = harvest_glossary_learned(
            getattr(session, "session_dir", None),
            reviewed_version,
            getattr(session, "session_id", "") or "",
            status="tentative", origin="review", weight=5,
        )
    except Exception:
        return {"learned": 0}
    if not isinstance(rep, dict):
        return {"learned": 0}
    try:
        learned = int(rep.get("learned") or 0)
    except (TypeError, ValueError):
        learned = 0
    if learned > 0:
        try:
            append_chat_message(
                getattr(session, "session_dir", None), role="system", kind="stage",
                text=f"검토가 바로잡은 표기 {learned}건을 미확정으로 학습",
            )
        except Exception:
            pass
    return rep


def _build_execution_trace(
    session: RecordingSession,
    bundle_path: Path,
    skill_version: str,
    transcript_reused: bool,
    questions_asked: bool,
    resumed_from_answer: bool,
) -> Dict[str, Any]:
    """실행 흔적 4종 (결함 7): 스킬 판본·입력 위치·출력은 등록 시 확정,
    수행 흔적(질문·재개·재사용)은 여기서 기록한다."""
    inputs = {"bundle": str(Path(bundle_path).resolve())}
    try:
        if session.memo_raw_path.is_file():
            inputs["memo_raw"] = str(session.session_dir.resolve() / "inputs" / session.memo_raw_path.name)
        attachments = session.list_attachments()
        if attachments:
            inputs["attachments"] = attachments
        if session.extra_paths_path.is_file():
            inputs["extra_paths"] = str(session.session_dir.resolve() / "inputs" / session.extra_paths_path.name)
    except OSError:
        pass
    return {
        "skill_version": skill_version,
        "skill_files": skill_input_names(),
        "inputs": inputs,
        "transcript_reused": transcript_reused,
        "questions_asked": questions_asked,
        "resumed_from_answer": resumed_from_answer,
    }
