"""회의 녹음 세션과 전사·작성·검토 작업을 연결하는 서버 패키지.

브라우저 녹음 청크, 시간 메모와 첨부 자료를 저장하고 중단된 세션을 복구한다.
`RecordingServer`는 세션 관리와 작업 인계를 맡는다. 포트를 열지 않으며 HTTP 경로는 호스트(`realminute.web`)가 낸다.
Python 표준 라이브러리만 사용한다.

호스트 설정(환경변수; 호스트 초기화에서 늦게 정해도 반영된다):
  MINUTES_REPO_ROOT          작성 에이전트가 도는 저장소(realminute.job과 같은 값). 기본은 현재 폴더.
  MINUTES_TRANSCRIBE_SCRIPT  전사 하위 프로세스로 돌릴 스크립트. 없으면 `python3 -m realminute.transcribe`.
  MINUTES_TRANSCRIBE_MODULE  같은 프로세스에서 전사 함수(길이 측정·분량 검사 등)를 불러올 모듈 이름.
                             기본 `realminute.transcribe`. 호스트가 감싼 모듈을 쓰면 그 이름을 준다.
  MINUTES_PRETRANSCRIBE      녹음 중 선전사 스위치. 기본 켬, 0/false/off/no면 끔(`realminute.pretranscribe`).
호스트 연결(등록): `set_host_paths`(정본 raw/wiki 루트·녹음 저장 루트), `set_trace_exporter`(작성 기록
내보내기). 등록이 없으면 정본 루트와 녹음 루트는
RealMinute 데이터 폴더(`$XDG_DATA_HOME/realminute`) 아래를 쓰고, 작성 기록 내보내기는 건너뛴다.
"""
from __future__ import annotations

# This package re-exports the names of the parts below, so hosts and tests use
# `realminute.recording.X` and `from realminute.recording import X`.
import sys as _sys
import types as _types

from . import config, audio, transcribing, meeting_paths, pipeline, inputs, session, manager, server

_PARTS = (config, audio, transcribing, meeting_paths, pipeline, inputs, session, manager, server)
# Globals a part rebinds with `global`: read and set on their owner, never a stale copy here.
_LIVE = {"export_opencode_session": config, "_canonical_layer_root_hook": config,
         "_recordings_root_hook": config, "_backfill_started": manager,
         "REPO_ROOT": config, "TRANSCRIBE_SCRIPT": config, "TRANSCRIBE_MODULE": config}

_PART_NAMES = {p.__name__.rpartition(".")[2] for p in _PARTS}
for _part in _PARTS:
    for _name, _value in vars(_part).items():
        if not _name.startswith("__") and _name not in _LIVE and _name not in _PART_NAMES:
            globals().setdefault(_name, _value)
_SHARED = frozenset(n for p in _PARTS for n in vars(p) if not n.startswith("__") and n not in _PART_NAMES)
__all__ = sorted(n for n in _SHARED if not n.startswith("_") and n != "TYPE_CHECKING")

# The host's facade test pins where these live; they are this package's public API.
for _obj in (RecordingServer, RecordingSession, SessionManager,  # noqa: F821
             trigger_meeting_pipeline_integration, resolve_default_recordings_dir):  # noqa: F821
    _obj.__module__ = __name__


class _Recording(_types.ModuleType):
    """Setting a name here sets it in every part that holds it, as one module's global would.

    Tests patch `realminute.recording.X` (monkeypatch, mock.patch), and each part reads X from
    its own globals, so the patch has to reach them.
    """

    def __getattr__(self, name):
        if name in _LIVE:
            return getattr(_LIVE[name], name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        if name in _LIVE:
            setattr(_LIVE[name], name, value)
            return
        super().__setattr__(name, value)
        if name in _SHARED:
            for part in _PARTS:
                if name in vars(part):
                    setattr(part, name, value)

    def __delattr__(self, name):
        if name in _LIVE:
            delattr(_LIVE[name], name)
            return
        super().__delattr__(name)
        if name in _SHARED:
            for part in _PARTS:
                if name in vars(part):
                    delattr(part, name)


_sys.modules[__name__].__class__ = _Recording
