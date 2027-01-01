"""realminute.recording is a package of parts that still behaves as the one module it used to be.

The host imports names from it and the tests patch `realminute.recording.X`; both must keep
reaching the code in the parts.
"""
from __future__ import annotations

import types

import pytest

import realminute.recording as recording


def part_names():
    return sorted({(part.__name__, name) for part in recording._PARTS for name in vars(part)
                   if not name.startswith("__") and name not in recording._PART_NAMES})


def test_every_part_global_is_the_same_object_on_the_package():
    for part_name, name in part_names():
        part = next(p for p in recording._PARTS if p.__name__ == part_name)
        assert getattr(recording, name) is vars(part)[name], (part_name, name)


def test_patching_the_package_reaches_every_part_and_undoes(monkeypatch):
    holders = [p for p in recording._PARTS if "subprocess" in vars(p)]
    assert len(holders) > 1
    original = recording.subprocess
    fake = types.SimpleNamespace()
    with monkeypatch.context() as m:
        m.setattr(recording, "subprocess", fake)
        assert all(vars(p)["subprocess"] is fake for p in holders)
    assert all(vars(p)["subprocess"] is original for p in holders)


def test_string_patch_target_reaches_the_part(monkeypatch):
    monkeypatch.setattr("realminute.recording.RECORDING_STALL_SEC", 7)
    assert recording.session.RECORDING_STALL_SEC == 7
    assert recording.config.RECORDING_STALL_SEC == 7


def test_globals_a_part_rebinds_are_read_live(monkeypatch):
    exporter = lambda **kwargs: {}  # noqa: E731
    monkeypatch.setattr(recording.config, "export_opencode_session", None)
    recording.set_trace_exporter(exporter)
    assert recording.export_opencode_session is exporter
    monkeypatch.setattr(recording, "export_opencode_session", None)
    assert recording.config.export_opencode_session is None


def test_host_api_keeps_its_module_name():
    for name in ("RecordingServer", "RecordingSession", "SessionManager",
                 "trigger_meeting_pipeline_integration", "resolve_default_recordings_dir"):
        assert getattr(recording, name).__module__ == "realminute.recording"


def test_star_import_exports_public_names_only():
    namespace = {}
    exec("from realminute.recording import *", namespace)
    assert "RecordingServer" in namespace and "export_opencode_session" in namespace
    assert not set(recording._PART_NAMES) & set(namespace)


def test_unknown_name_raises():
    with pytest.raises(AttributeError):
        recording.no_such_name  # noqa: B018
