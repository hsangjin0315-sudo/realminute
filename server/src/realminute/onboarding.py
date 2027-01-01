from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import threading
from typing import Any, Callable, Mapping, MutableMapping
import unicodedata

from realminute.ai import catalog
from realminute.fields import is_whole_number
from realminute.fileio import atomic_write_text

ONBOARDING_VERSION = 1
ONBOARDING_FILENAME = "onboarding.json"
MAX_STEP = 10
MAX_DISPLAY_NAME = 80
MAX_ORG_NAME = 120
MAX_SKIPPED_STEPS = 20
MAX_STEP_ID = 40
MAX_PROVIDER = 40
MAX_MODEL = 80

TRANSCRIPTION_MODES = ("local", "api")
AUTHORING_MODES = ("local", "subscription", "api")
AI_MODES = {
    "transcription": TRANSCRIPTION_MODES,
    "authoring": AUTHORING_MODES,
}

_TOP_KEYS = frozenset({"step", "step_layout", "display_name", "org_name", "skipped_steps", "complete", "ai"})
_AI_STAGE_KEYS = frozenset({"mode", "provider", "model", "key_stored"})
_FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_ORG_FORBIDDEN_CHARS_RE = re.compile(r"[<>`{}|]")
_ORG_SPOOF_RE = re.compile(r"작성\s*조직\s*[:：]")
_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|secret|token|password|passwd|credential|auth[_-]?header|private[_-]?key|^key$)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{24,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|A[KS]IA[0-9A-Z]{16}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{22,}"
    r"|(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_-]{20,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|bearer\s+\S+"
    r"|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+)",
    re.IGNORECASE,
)
_WRITE_LOCK = threading.Lock()


class OnboardingRefused(ValueError):
    safe_to_show = True


class OnboardingCorruptError(OnboardingRefused):
    pass


def onboarding_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / ONBOARDING_FILENAME


def default_onboarding() -> dict[str, Any]:
    return {
        "onboarding_version": ONBOARDING_VERSION,
        "step": 0,
        "completed_at": None,
        "skipped_steps": [],
        "display_name": "",
        "org_name": "",
        "authoring_consent": None,
        "ai": {
            "transcription": {
                "mode": "local",
                "provider": "whisper",
                "model": "ggml-base.bin",
                "key_stored": False,
            },
            "authoring": {
                "mode": "local",
                "provider": "extractive",
                "model": "",
                "key_stored": False,
            },
        },
    }


def _has_forbidden_char(value: str) -> bool:
    return any(unicodedata.category(ch) in _FORBIDDEN_UNICODE_CATEGORIES for ch in value)


def _reject_secret_value(value: str) -> None:
    if _SECRET_VALUE_RE.search(value):
        raise OnboardingRefused("비밀값처럼 보이는 값은 첫 설정 파일에 저장하지 않습니다.")


def _clean_text(value: Any, *, field: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise OnboardingRefused(f"{field} 값이 문자열이 아닙니다.")
    if _has_forbidden_char(value):
        raise OnboardingRefused(f"{field} 값에 허용되지 않는 제어 문자가 있습니다.")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise OnboardingRefused(f"{field} 값은 {max_len}자 이하로 입력하세요.")
    _reject_secret_value(cleaned)
    return cleaned


def _clean_org_name(value: Any) -> str:
    cleaned = _clean_text(value, field="org_name", max_len=MAX_ORG_NAME)
    if _ORG_FORBIDDEN_CHARS_RE.search(cleaned) or _ORG_SPOOF_RE.search(cleaned):
        raise OnboardingRefused("조직명에 허용되지 않는 문자나 구문이 있습니다.")
    return cleaned


def _reject_secret_keys(mapping: Mapping[str, Any]) -> None:
    for key in mapping:
        if isinstance(key, str) and _SECRET_KEY_RE.search(key):
            raise OnboardingRefused("비밀값은 첫 설정 파일에 저장하지 않습니다.")


def _validate_skipped_steps(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise OnboardingRefused("skipped_steps 값이 목록이 아닙니다.")
    if len(value) > MAX_SKIPPED_STEPS:
        raise OnboardingRefused(f"건너뛴 단계는 {MAX_SKIPPED_STEPS}개 이하로 저장하세요.")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        step_id = _clean_text(item, field="skipped_steps", max_len=MAX_STEP_ID)
        if not step_id:
            raise OnboardingRefused("skipped_steps 항목이 비어 있습니다.")
        if step_id not in seen:
            seen.add(step_id)
            out.append(step_id)
    return out


def _merge_ai_stage(stage: str, current: Mapping[str, Any], patch: Any) -> dict[str, Any]:
    if not isinstance(patch, Mapping):
        raise OnboardingRefused(f"ai.{stage} 값이 객체가 아닙니다.")
    _reject_secret_keys(patch)
    if set(patch) - _AI_STAGE_KEYS:
        raise OnboardingRefused(f"ai.{stage}에 허용되지 않는 항목이 있습니다.")
    merged = dict(current)
    if "mode" in patch:
        mode = patch["mode"]
        allowed = AI_MODES[stage]
        if not isinstance(mode, str) or mode not in allowed:
            raise OnboardingRefused(f"ai.{stage}.mode는 {', '.join(allowed)} 중 하나여야 합니다.")
        merged["mode"] = mode
    if "provider" in patch:
        merged["provider"] = _clean_text(patch["provider"], field=f"ai.{stage}.provider", max_len=MAX_PROVIDER)
    if "model" in patch:
        merged["model"] = _clean_text(patch["model"], field=f"ai.{stage}.model", max_len=MAX_MODEL)
    if "key_stored" in patch:
        if not isinstance(patch["key_stored"], bool):
            raise OnboardingRefused(f"ai.{stage}.key_stored 값이 불리언이 아닙니다.")
        merged["key_stored"] = patch["key_stored"]
    return merged


def _set_progress(state: dict[str, Any], values: Mapping[str, Any]) -> None:
    marked = "step_layout" in values
    if marked and values["step_layout"] != "three":
        raise OnboardingRefused("첫 설정의 단계 형식을 확인하세요.")
    limit = 3 if marked else MAX_STEP
    if not is_whole_number(values.get("step"), 0, limit):
        raise OnboardingRefused(f"step 값은 0~{limit} 사이 정수여야 합니다.")
    state["step"] = values["step"]
    if marked:
        state["step_layout"] = "three"
    else:
        state.pop("step_layout", None)


def _normalize_loaded(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise OnboardingCorruptError("첫 설정 파일 형식이 올바르지 않습니다. 기존 파일은 그대로 두었습니다.")
    version = raw.get("onboarding_version")
    if version is not None and version != ONBOARDING_VERSION:
        raise OnboardingCorruptError("지원하지 않는 첫 설정 파일 버전입니다. 기존 파일은 그대로 두었습니다.")
    state = default_onboarding()
    if raw.get("step") is not None or "step_layout" in raw:
        try:
            _set_progress(state, raw)
        except OnboardingRefused as exc:
            raise OnboardingCorruptError("첫 설정 파일의 진행 단계 항목이 손상되었습니다. 기존 파일은 그대로 두었습니다.") from exc
    if "completed_at" in raw and raw["completed_at"] is not None:
        completed_at = raw["completed_at"]
        if not isinstance(completed_at, str) or not completed_at.strip() or _has_forbidden_char(completed_at):
            raise OnboardingCorruptError("첫 설정 파일의 완료 시각 항목이 손상되었습니다. 기존 파일은 그대로 두었습니다.")
        state["completed_at"] = completed_at.strip()
    if "skipped_steps" in raw:
        try:
            state["skipped_steps"] = _validate_skipped_steps(raw["skipped_steps"])
        except ValueError as exc:
            raise OnboardingCorruptError("첫 설정 파일의 건너뛴 단계 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    if "display_name" in raw:
        try:
            state["display_name"] = _clean_text(raw["display_name"], field="display_name", max_len=MAX_DISPLAY_NAME)
        except ValueError as exc:
            raise OnboardingCorruptError("첫 설정 파일의 표시 이름 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    if "org_name" in raw:
        try:
            state["org_name"] = _clean_org_name(raw["org_name"])
        except ValueError as exc:
            raise OnboardingCorruptError("첫 설정 파일의 조직명 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    consent = raw.get("authoring_consent")
    if consent is not None:
        if (not isinstance(consent, Mapping) or set(consent) != {"provider", "at", "auto"}
                or not isinstance(consent["provider"], str) or not isinstance(consent["at"], str)
                or not isinstance(consent["auto"], bool)):
            raise OnboardingCorruptError("첫 설정 파일의 AI 작성 동의 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.")
        state["authoring_consent"] = dict(consent)
    also = raw.get("connected_writers")
    if also is not None:
        if (not isinstance(also, Mapping)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in also.items())):
            raise OnboardingCorruptError("첫 설정 파일의 연결한 작성 AI 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.")
        _set_others(state, dict(also))
    raw_ai = raw.get("ai")
    if raw_ai is not None:
        if not isinstance(raw_ai, Mapping):
            raise OnboardingCorruptError("첫 설정 파일의 AI 설정 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.")
        for stage in AI_MODES:
            stage_raw = raw_ai.get(stage)
            if stage_raw is not None:
                try:
                    state["ai"][stage] = _merge_ai_stage(stage, state["ai"][stage], stage_raw)
                except ValueError as exc:
                    raise OnboardingCorruptError("첫 설정 파일의 AI 설정 항목이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    return state


def load_onboarding(data_dir: Path | str) -> dict[str, Any]:
    path = onboarding_path(data_dir)
    if path.is_symlink():
        raise OnboardingCorruptError("첫 설정 파일이 심볼릭 링크여서 읽지 않았습니다.")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_onboarding()
    except (OSError, UnicodeDecodeError) as exc:
        raise OnboardingCorruptError("첫 설정 파일을 읽을 수 없습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OnboardingCorruptError("첫 설정 파일이 손상되었습니다. 원본 파일은 덮어쓰지 않았습니다.") from exc
    return _normalize_loaded(raw)


def apply_onboarding_patch(current: Mapping[str, Any], patch: Any) -> dict[str, Any]:
    if not isinstance(patch, Mapping):
        raise OnboardingRefused("첫 설정 요청 본문은 JSON 객체여야 합니다.")
    _reject_secret_keys(patch)
    if set(patch) - _TOP_KEYS:
        raise OnboardingRefused("허용되지 않는 첫 설정 항목이 있습니다.")
    state = _normalize_loaded(current)
    if "step" in patch or "step_layout" in patch:
        _set_progress(state, patch)
    if "display_name" in patch:
        state["display_name"] = _clean_text(patch["display_name"], field="display_name", max_len=MAX_DISPLAY_NAME)
    if "org_name" in patch:
        state["org_name"] = _clean_org_name(patch["org_name"])
    if "skipped_steps" in patch:
        state["skipped_steps"] = _validate_skipped_steps(patch["skipped_steps"])
    if "complete" in patch:
        if not isinstance(patch["complete"], bool):
            raise OnboardingRefused("complete 값이 불리언이 아닙니다.")
        if patch["complete"]:
            state["completed_at"] = state["completed_at"] or datetime.now(timezone.utc).isoformat()
        else:
            state["completed_at"] = None
    if "ai" in patch:
        ai_patch = patch["ai"]
        if not isinstance(ai_patch, Mapping):
            raise OnboardingRefused("ai 값이 객체가 아닙니다.")
        _reject_secret_keys(ai_patch)
        if set(ai_patch) - set(AI_MODES):
            raise OnboardingRefused("허용되지 않는 ai 항목이 있습니다.")
        for stage, stage_patch in ai_patch.items():
            state["ai"][stage] = _merge_ai_stage(stage, state["ai"][stage], stage_patch)
        if state["authoring_consent"] and consented_writer(state) is None:
            state["authoring_consent"] = None
            _set_others(state, {})
    state["onboarding_version"] = ONBOARDING_VERSION
    return state


def _write_state(path: Path, state: Mapping[str, Any]) -> None:
    atomic_write_text(
        path,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        refuse_symlink=True,
        fsync_dir=True,
    )


def update_onboarding(data_dir: Path | str, patch: Any) -> dict[str, Any]:
    with _WRITE_LOCK:
        updated = apply_onboarding_patch(load_onboarding(data_dir), patch)
        _write_state(onboarding_path(data_dir), updated)
        return updated


def _set_others(state: dict[str, Any], others: dict[str, str]) -> None:
    if others:
        state["connected_writers"] = others
    else:
        state.pop("connected_writers", None)


def connected_writers(state: Mapping[str, Any]) -> list[str]:
    consent = consented_writer(state)
    first = [consent["provider"]] if consent else []
    return first + [p for p in state.get("connected_writers", {}) if p not in first]


def disconnect_writer(data_dir: Path | str, provider: str) -> dict[str, Any]:
    with _WRITE_LOCK:
        state = load_onboarding(data_dir)
        others = dict(state.get("connected_writers", {}))
        others.pop(provider, None)
        _set_others(state, others)
        if (state["authoring_consent"] or {}).get("provider") == provider:
            state["authoring_consent"] = None
            state["ai"]["authoring"].update(mode="local", provider="extractive", model="")
        _write_state(onboarding_path(data_dir), state)
        return state


def _writer_mode(provider: str) -> str:
    engine = catalog.PROVIDERS.get(provider)
    return {"key": "api", "address": "local"}.get(engine.connect if engine else "", "subscription")


def set_authoring_consent(data_dir: Path | str, provider: str, auto: bool = False) -> dict[str, Any]:
    external = provider != "extractive"
    with _WRITE_LOCK:
        state = load_onboarding(data_dir)
        mode = _writer_mode(provider) if external else "local"
        others = dict(state.get("connected_writers", {})) if external else {}
        previous = consented_writer(state)
        if external:
            if previous:
                others[previous["provider"]] = previous["at"]
            others.pop(provider, None)
        _set_others(state, others)
        state["ai"]["authoring"].update(mode=mode, provider=provider, model="")
        state["authoring_consent"] = ({"provider": provider, "at": datetime.now(timezone.utc).isoformat(),
                                       "auto": auto} if external else None)
        _write_state(onboarding_path(data_dir), state)
        return state


def consented_writer(state: Mapping[str, Any]) -> Mapping[str, Any] | None:
    consent = state["authoring_consent"]
    chosen = state["ai"]["authoring"]
    if (consent and chosen["provider"] == consent["provider"]
            and chosen["mode"] == _writer_mode(consent["provider"])):
        return consent
    return None


def reset_corrupt_onboarding(
    data_dir: Path | str, before_replace: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    path = onboarding_path(data_dir)
    with _WRITE_LOCK:
        if path.is_symlink():
            raise OnboardingRefused("첫 설정 파일이 심볼릭 링크여서 복구하지 않았습니다.")
        try:
            load_onboarding(data_dir)
        except OnboardingCorruptError:
            pass
        else:
            raise OnboardingRefused("첫 설정 파일이 손상되지 않아 새로 시작하지 않았습니다.")
        before_replace()
        backup_name: str | None = None
        if path.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = path.with_name(f"onboarding.corrupt-{stamp}-{secrets.token_hex(4)}.json")
            os.replace(path, backup_path)
            backup_name = backup_path.name
        fresh = default_onboarding()
        atomic_write_text(
            path,
            json.dumps(fresh, ensure_ascii=False, indent=2) + "\n",
            refuse_symlink=True,
            fsync_dir=True,
        )
        return {"onboarding": fresh, "backup_name": backup_name}


def sync_host_org_env(org_name: str, env: MutableMapping[str, str] | None = None, *,
                      fallback: str = "") -> None:
    cleaned = _clean_org_name(org_name)
    target: MutableMapping[str, str] = os.environ if env is None else env
    if cleaned:
        target["MINUTES_HOST_ORG"] = cleaned
    elif fallback:
        target["MINUTES_HOST_ORG"] = fallback
    else:
        target.pop("MINUTES_HOST_ORG", None)
