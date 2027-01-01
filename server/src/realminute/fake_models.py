from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

FAKE_MODELS_ENV = "MINUTES_FAKE_MODELS"

FAKE_SCENARIOS = (
    "ok",
    "silence-invented",
    "wrong-language",
    "partial",
    "empty",
    "garbage",
)

_FAKE_DEFAULT_DURATION_SEC = 120.0


def fake_scenario() -> Optional[str]:
    raw = (os.environ.get(FAKE_MODELS_ENV) or "").strip().lower()
    return raw or None


def require_fake_scenario(scenario: Optional[str] = None) -> str:
    raw = str(scenario if scenario is not None else (fake_scenario() or "")).strip().lower()
    if not raw:
        raise RuntimeError(
            f"{FAKE_MODELS_ENV} is not set: a fake needs an explicit scenario "
            f"(one of: {', '.join(FAKE_SCENARIOS)})"
        )
    if raw not in FAKE_SCENARIOS:
        raise RuntimeError(
            f"Unknown {FAKE_MODELS_ENV} scenario: {raw!r} "
            f"(expected one of: {', '.join(FAKE_SCENARIOS)})"
        )
    return raw


def transcribe_client_if_fake(default_factory: Callable[[], Any]) -> Any:
    scenario = fake_scenario()
    if scenario is None:
        return default_factory()
    return FakeTranscribeClient(scenario)


def _format_hhmmss(sec: float) -> str:
    tot = max(0, int(round(sec)))
    return f"{tot // 3600:02d}:{(tot % 3600) // 60:02d}:{tot % 60:02d}"


def _fake_segment(speaker: str, start: float, end: float, text: str) -> Dict[str, Any]:
    return {
        "speaker": speaker,
        "start": _format_hhmmss(start),
        "end": _format_hhmmss(end),
        "start_sec": float(start),
        "end_sec": float(end),
        "text": text,
    }


_FAKE_KOREAN_LINES = (
    "안녕하세요, 새벼리컨설팅 주간 협의를 시작합니다",
    "메콩 물관리 사업 현장 일정을 확인합니다",
    "다음 분기 파견 계획을 합의합니다",
    "결정 사항을 정리하고 회의를 마칩니다",
)

_FAKE_ENGLISH_LINES = (
    "Hello, starting the Saebyeori weekly check-in",
    "First, the Mekong water project field schedule",
    "We agree on the next quarter dispatch plan",
    "Wrapping up with today's decisions",
)

_FAKE_GARBAGE_TEXT = "ㅁ" * 300


def _fake_segments(scenario: str, duration: float) -> List[Dict[str, Any]]:
    if scenario == "empty":
        return []
    if scenario == "garbage":
        return [
            {"speaker": "", "start": "", "end": "",
             "start_sec": None, "end_sec": None, "text": _FAKE_GARBAGE_TEXT},
            {"speaker": "", "start": "", "end": "",
             "start_sec": None, "end_sec": None, "text": "   "},
        ]
    lines = _FAKE_ENGLISH_LINES if scenario == "wrong-language" else _FAKE_KOREAN_LINES
    bounds = [0.0, duration * 0.25, duration * 0.5, duration * 0.75, duration]
    if scenario == "partial":
        return [_fake_segment("spk_1", bounds[0], bounds[1], lines[0])]
    return [
        _fake_segment(f"spk_{(i % 2) + 1}", bounds[i], bounds[i + 1], line)
        for i, line in enumerate(lines)
    ]


class FakeTranscribeClient:
    def __init__(self, scenario: Optional[str] = None):
        self.scenario = require_fake_scenario(scenario)

    def _duration(self, audio_path: Any) -> float:
        try:
            from .transcribe import resolve_audio_duration_sec
            measured = resolve_audio_duration_sec(Path(audio_path))
        except Exception:
            measured = None
        if measured and measured > 0:
            return float(measured)
        return _FAKE_DEFAULT_DURATION_SEC

    def _result(self, audio_path: Any, engine: str) -> Dict[str, Any]:
        segments = _fake_segments(self.scenario, self._duration(audio_path))
        texts = [
            str(seg.get("text") or "").strip()
            for seg in segments
            if isinstance(seg, dict) and str(seg.get("text") or "").strip()
        ]
        return {
            "segments": segments,
            "full_transcript": "\n".join(texts),
            "metadata": {
                "audio_file": str(audio_path),
                "model": f"fake/{self.scenario}",
                "engine": engine,
                "segments_count": len(segments),
                "fake_scenario": self.scenario,
                "finishReason": "STOP",
                "finish_reason": "STOP",
            },
        }

    def transcribe(
        self,
        audio_path: Path,
        custom_vocabulary: Optional[List[str]] = None,
        model: str = "fake",
        language_codes: Optional[List[str]] = None,
        mode: str = "diarized",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        return self._result(audio_path, engine="transcribe")

    def transcribe_llm(
        self,
        audio_path: Path,
        model: Optional[str] = None,
        languages: Optional[List[str]] = None,
        custom_vocabulary: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return self._result(audio_path, engine="llm")


_FAKE_DEMO_MINUTES = (
    "# 새벼리컨설팅 주간 협의\n-메콩 물관리 역량강화 사업\n\n"
    "2026-10-27. 가짜 작성;\n\n"
    "## 회의 개요\n- 목적: 사업 일정 협의 — 쟁점 확인\n- 일시: 미확인\n- 장소: 미확인\n- 참석자:\n"
    "  - 새벼리컨설팅: 담당자\n\n"
    "## 주요 결정사항 및 합의사항\n- 다음 분기 현장 일정을 합의함\n\n"
    "## 향후 계획(안)\n- 현장 일정 확정 (새벼리컨설팅)\n"
    "  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 일정\n- 세부 내용\n"
)

_FAKE_INVALID_MINUTES = "# 가짜 검토본\n\n구조 없음\n"
_FAKE_GARBAGE_MINUTES = "### 깨진 본문 (((\n\n- 목적 아님\n"

_SCENARIO_MINUTES = {
    "ok": _FAKE_DEMO_MINUTES,
    "silence-invented": _FAKE_DEMO_MINUTES,
    "wrong-language": _FAKE_DEMO_MINUTES,
    "partial": _FAKE_DEMO_MINUTES,
    "empty": "",
    "garbage": _FAKE_GARBAGE_MINUTES,
}


def build_fake_authoring_runner(**kwargs: Any) -> "ScenarioFakeReviewRunner":
    return ScenarioFakeReviewRunner(scenario=require_fake_scenario(), **kwargs)


def build_fake_review_runner(**kwargs: Any) -> "ScenarioFakeReviewRunner":
    return ScenarioFakeReviewRunner(scenario=require_fake_scenario(), **kwargs)


class FakeAuthoringRunner:
    def __init__(self, succeed: bool = True, minutes_text: str = "",
                 ask_first: bool = False, ask_with_files: bool = False,
                 followup_questions=None, scenario: Optional[str] = None,
                 **_ignored: Any):
        if scenario is not None:
            scenario = require_fake_scenario(scenario)
        self.scenario = scenario
        self.succeed = succeed
        self.calls: List[Any] = []
        self._minutes_text = minutes_text
        self._ask_first = ask_first
        self._asked = False
        self._ask_with_files = ask_with_files
        self._followup_questions = list(followup_questions or [])
        self._cancel_flags: Dict[str, bool] = {}

    def _minutes(self, session_dir=None) -> str:
        text = self._minutes_raw()
        if session_dir is not None:
            meta_file = Path(session_dir) / "metadata.json"
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            if meta.get("title_source") == "explicit" and meta.get("title"):
                lines = text.split("\n")
                for i, line in enumerate(lines):
                    if line.startswith("# "):
                        lines[i] = "# " + meta["title"]
                        break
                text = "\n".join(lines)
        return text

    def _minutes_raw(self) -> str:
        if self._minutes_text:
            return self._minutes_text
        if self.scenario is not None:
            return _SCENARIO_MINUTES[self.scenario]
        return (
            "# 테스트 회의\n-테스트 사업\n\n"
            "2026-09-13. 테스트 작성;\n\n"
            "## 회의 개요\n- 목적: 테스트 협의 — 쟁점 확인\n- 일시: 미확인\n- 장소: 미확인\n- 참석자:\n"
            "  - 테스트 기관: 홍길동 본부장\n\n"
            "## 주요 결정사항 및 합의사항\n- 테스트 결정을 합의함\n\n"
            "## 향후 계획(안)\n- 테스트 과제 (테스트 기관)\n"
            "  - 세부 내용\n\n"
            "## [붙임] 상세회의록\n### 안건 1: 테스트\n- 세부 내용\n"
        )

    def _write_minutes_file(self, bundle_path) -> list:
        session_dir = Path(bundle_path).parent
        minutes_dir = session_dir / "minutes"
        existing = []
        if minutes_dir.is_dir():
            existing = [int(p.name[1:]) for p in minutes_dir.iterdir()
                        if p.is_dir() and p.name[1:].isdigit()]
        version = (max(existing) if existing else 0) + 1
        version_dir = minutes_dir / f"v{version}"
        version_dir.mkdir(parents=True, exist_ok=True)
        target = version_dir / "minutes.md"
        text = self._minutes(session_dir)
        target.write_text(text, encoding="utf-8")
        return [{
            "version": version, "name": "minutes.md", "kind": "main",
            "rel": f"minutes/v{version}/minutes.md",
            "path": str(target.resolve()),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }]

    def _questions_path(self, session_dir: Path) -> Path:
        from .job import PENDING_QUESTIONS_FILENAME
        path = session_dir / PENDING_QUESTIONS_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _write_gate_receipt(self, session_dir: Path) -> None:
        from .job import GATE_IDS, GATE_RECEIPT_FILENAME
        session_dir.joinpath(GATE_RECEIPT_FILENAME).parent.mkdir(parents=True, exist_ok=True)
        session_dir.joinpath(GATE_RECEIPT_FILENAME).write_text(
            json.dumps({
                gate: {"done": True, "note": f"{gate} 수행", "sources": []}
                for gate in GATE_IDS
            }),
            encoding="utf-8",
        )

    def run(self, argv, bundle_path, profile, env=None, model=None,
            should_cancel=None) -> Dict[str, Any]:
        self.calls.append({"argv": list(argv), "bundle": str(bundle_path), "profile": dict(profile)})
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert argv[1] == "run" and not argv[2].startswith("-")
        assert "--agent" in argv
        if not self.succeed:
            return {"ok": False, "error": "fake authoring failure (작성기 실패 경로 검증용)"}
        if self._ask_first and not self._asked:
            self._asked = True
            session_dir = Path(bundle_path).parent
            self._questions_path(session_dir).write_text(
                json.dumps({"questions": [{"id": "q1", "question": "회의 일시를 알려주세요"}]}),
                encoding="utf-8",
            )
            return {
                "ok": True, "report_text": "확인 질문 1건",
                "output_files": [], "questions": [{"id": "q1", "question": "회의 일시를 알려주세요"}],
                "opencode_session": "fake-sess-1",
            }
        if self._ask_with_files:
            session_dir = Path(bundle_path).parent
            files = self._write_minutes_file(bundle_path)
            questions = [{"id": "q1", "question": "회의 일시를 알려주세요",
                          "context": "본문 3행 현재 기재 내용"}]
            self._questions_path(session_dir).write_text(
                json.dumps({"questions": questions}), encoding="utf-8",
            )
            return {
                "ok": True, "report_text": "가짜 작성 완료 보고 + 확인 질문 1건",
                "output_files": files,
                "questions": questions, "opencode_session": "fake-sess-1",
            }
        session_dir = Path(bundle_path).parent
        self._write_gate_receipt(session_dir)
        return {
            "ok": True, "report_text": "가짜 작성 완료 보고",
            "output_files": self._write_minutes_file(bundle_path),
            "questions": [], "opencode_session": "fake-sess-1",
        }

    def resume(self, bundle_path, profile, meeting_meta, answers, opencode_session,
               extra_inputs=(), current_version=None, next_version=None,
               env=None, should_cancel=None) -> Dict[str, Any]:
        self.calls.append({"resume": True, "answers": list(answers),
                           "opencode_session": opencode_session,
                           "current_version": current_version,
                           "next_version": next_version})
        assert opencode_session == "fake-sess-1"
        assert answers, "답변 없이 재개할 수 없음"
        session_dir = Path(bundle_path).parent
        if self._followup_questions:
            files = self._write_minutes_file(bundle_path)
            self._questions_path(session_dir).write_text(
                json.dumps({"questions": self._followup_questions}),
                encoding="utf-8",
            )
            return {
                "ok": True, "report_text": "답변 반영 완료 보고 + 후속 질문",
                "output_files": files,
                "questions": list(self._followup_questions),
                "opencode_session": "fake-sess-1",
            }
        try:
            self._questions_path(Path(bundle_path).parent).unlink()
        except OSError:
            pass
        self._write_gate_receipt(session_dir)
        return {
            "ok": True, "report_text": "답변 반영 완료 보고",
            "output_files": self._write_minutes_file(bundle_path),
            "questions": [], "opencode_session": "fake-sess-1",
        }


class ScenarioFakeAuthoringRunner(FakeAuthoringRunner):
    def run(self, argv, bundle_path, profile, env=None, model=None,
            should_cancel=None) -> Dict[str, Any]:
        argv = list(argv)
        if len(argv) > 2 and argv[1] in ("run", "-p"):
            if argv[1] == "run":
                return super().run(argv, bundle_path, profile, env=env,
                                   model=model, should_cancel=should_cancel)
            self.calls.append({"argv": argv, "bundle": str(bundle_path),
                               "profile": dict(profile)})
            if not self.succeed:
                return {"ok": False, "error": "fake authoring failure (작성기 실패 경로 검증용)"}
            session_dir = Path(bundle_path).parent
            self._write_gate_receipt(session_dir)
            return {
                "ok": True, "report_text": "가짜 작성 완료 보고",
                "output_files": self._write_minutes_file(bundle_path),
                "questions": [], "opencode_session": "fake-sess-1",
            }
        return super().run(argv, bundle_path, profile, env=env,
                           model=model, should_cancel=should_cancel)

    def continue_unwritten(self, bundle_path, profile, meeting_meta, opencode_session,
                            env=None, extra_inputs=(),
                            should_cancel=None) -> Dict[str, Any]:
        self.calls.append({"continue_unwritten": True, "opencode_session": opencode_session})
        session_dir = Path(bundle_path).parent
        self._write_gate_receipt(session_dir)
        return {
            "ok": True, "report_text": "가짜 이어쓰기 완료 보고",
            "output_files": self._write_minutes_file(bundle_path),
            "questions": [], "opencode_session": opencode_session or "fake-sess-1",
        }

    def revise(self, bundle_path, profile, meeting_meta, message, opencode_session,
               extra_inputs=(), env=None,
               should_cancel=None) -> Dict[str, Any]:
        self.calls.append({"revise": True, "message": str(message)[:200],
                           "opencode_session": opencode_session})
        session_dir = Path(bundle_path).parent
        self._write_gate_receipt(session_dir)
        return {
            "ok": True, "report_text": "가짜 수정 반영 보고",
            "output_files": self._write_minutes_file(bundle_path),
            "questions": [], "opencode_session": opencode_session or "fake-sess-1",
        }

    def close(self) -> None:
        return None

    def _cancel_key(self, session_dir: Any) -> str:
        return str(session_dir)

    def request_cancel(self, session_dir: Any) -> None:
        self._cancel_flags[self._cancel_key(session_dir)] = True

    def clear_cancel(self, session_dir: Any) -> None:
        self._cancel_flags.pop(self._cancel_key(session_dir), None)

    def cancel_requested(self, session_dir: Any) -> bool:
        return bool(self._cancel_flags.get(self._cancel_key(session_dir)))

    def cancel(self, session_dir: Any, opencode_session: Any = None) -> Dict[str, Any]:
        self.calls.append({"cancel": True, "opencode_session": opencode_session})
        self.request_cancel(session_dir)
        return {"ok": True, "aborted": False, "rejected_questions": []}


class FakeReviewRunner(FakeAuthoringRunner):
    def __init__(self, *args, review_fail: bool = False, review_invalid: bool = False,
                 review_text: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self.review_fail = review_fail
        self.review_invalid = review_invalid
        self.review_text = review_text
        self.review_calls: List[Any] = []

    def review(self, bundle_path, profile, meeting_meta, source_record, extra_inputs=(),
             env=None, should_cancel=None) -> Dict[str, Any]:
        self.review_calls.append({"source": dict(source_record), "meeting_meta": dict(meeting_meta),
                                  "extra_inputs": list(extra_inputs)})
        if self.review_fail:
            return {"ok": False, "error": "fake review failure", "review_model": "fake/review"}
        session_dir = Path(bundle_path).parent
        src = int(source_record["version"])
        if self.review_invalid:
            text = _FAKE_INVALID_MINUTES
        elif self.scenario in ("empty", "garbage") and not self.review_text:
            text = _SCENARIO_MINUTES[self.scenario]
        else:
            source_text = (session_dir / "minutes" / f"v{src}" / "minutes.md").read_text(encoding="utf-8")
            text = (self.review_text or source_text.rstrip("\n") + "\n- (검토) D4 출처표기 정리\n")
        target_dir = session_dir / "minutes" / f"v{src + 1}"
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "minutes.md").write_text(text, encoding="utf-8")
        return {
            "ok": True, "report_text": "D4 · 주요 결정사항 · 출처표기 제거",
            "review_model": "fake/review", "review_skill_version": "rev-digest",
            "review_skill_files": ["meeting-master-schema.md", "review-checklist.md"],
            "argv": ["opencode", "run", "검토", "--agent", "minutes-review"],
            "output_files": [{
                "version": src + 1, "name": "minutes.md", "kind": "main",
                "rel": f"minutes/v{src + 1}/minutes.md",
                "path": str((target_dir / "minutes.md").resolve()),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }],
            "questions": [],
        }


class ScenarioFakeReviewRunner(ScenarioFakeAuthoringRunner, FakeReviewRunner):
    pass
