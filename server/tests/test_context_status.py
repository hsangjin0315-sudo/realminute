from types import SimpleNamespace
from realminute import context, job


def test_source_failures_are_distinct_from_disabled_and_empty_success(monkeypatch):
    monkeypatch.setattr(context, "resolve_search_provider", lambda: SimpleNamespace(name="demo", search=lambda *a, **kw: []))
    monkeypatch.setattr(context, "resolve_project_registry", lambda: SimpleNamespace(name="none"))
    def broken(): raise ValueError("Synthetic bad provider")
    monkeypatch.setattr(context, "resolve_vocabulary_provider", broken)
    assert context.context_source_status(query="Synthetic meeting") == {
        "search": {"status": "ok"}, "projects": {"status": "disabled"},
        "vocabulary": {"status": "error", "error_code": "configuration_error"}}


def test_relative_search_command_is_bound_to_the_host_root(tmp_path):
    import shlex
    command = job.resolve_search_cli("./bin/context-tool --flag", tmp_path)
    assert shlex.split(command) == [str(tmp_path / "bin/context-tool"), "--flag"]


def test_cli_provider_configuration_error_is_machine_readable(monkeypatch, capsys):
    import json
    def broken(): raise ValueError("Synthetic bad provider")
    monkeypatch.setattr(context, "resolve_project_registry", broken)
    assert context.main(["project", "list"]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "configuration_error"


def test_optional_vocabulary_failure_does_not_stop_transcription(monkeypatch):
    from realminute import transcribe
    from pathlib import Path
    def broken(*a, **kw): raise ValueError("Synthetic bad vocabulary")
    monkeypatch.setattr(transcribe, "extract_custom_vocabulary", broken)
    monkeypatch.setattr(transcribe, "GeminiTranscribeClient", lambda: SimpleNamespace(transcribe=lambda *a, **kw: {"segments": []}))
    result = transcribe.run_transcription_pipeline(Path("synthetic.wav"), dry_run=True)
    assert result is not None


def test_context_status_is_saved_with_the_job_and_available_after_reload(tmp_path, monkeypatch):
    import json
    from unittest.mock import Mock
    from realminute.recording import RecordingServer
    snapshot = {"search": {"status": "error", "error_code": "backend_error"}}
    monkeypatch.setattr(context, "context_source_status", lambda *a: snapshot)
    record = {"job_id": "job-context", "stage": "authoring", "session_id": "demo-context", "request": {}, "result": {"progress_text": "keep"}}
    server = RecordingServer.__new__(RecordingServer)
    server.job_store = SimpleNamespace(load=lambda key: record, update=Mock(), jobs_dir=tmp_path / "jobs", find_active=lambda *a: None)
    session = SimpleNamespace(session_dir=tmp_path, project="Synthetic project", project_id="demo-project", display_title=lambda: "Synthetic meeting")
    server.session_manager = SimpleNamespace(get_session_for_write=lambda key: session)
    server._record_context_status("job-context")
    saved = json.loads((tmp_path / "context-status.json").read_text())
    assert saved["job_id"] == "job-context" and saved["sources"] == snapshot
    assert server.job_store.update.call_args.kwargs["result"]["progress_text"] == "keep"


def test_a_cancelled_job_cannot_publish_a_late_source_snapshot(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from realminute.recording import RecordingServer
    record = {"stage": "authoring", "session_id": "demo-cancel", "result": {}}
    session = SimpleNamespace(session_dir=tmp_path, project="", project_id="", display_title=lambda: "Synthetic cancelled")
    server = RecordingServer.__new__(RecordingServer)
    server.job_store = SimpleNamespace(load=lambda key: record, update=Mock(), jobs_dir=tmp_path / "jobs", find_active=lambda *a: None)
    server.session_manager = SimpleNamespace(get_session_for_write=lambda key: session)
    def slow_check(*args):
        record["stage"] = "cancelled"
        return {"search": {"status": "ok"}}
    monkeypatch.setattr(context, "context_source_status", slow_check)
    server._record_context_status("job-cancel")
    assert not (tmp_path / "context-status.json").exists()
    server.job_store.update.assert_not_called()


def test_weekly_plan_and_vocabulary_backend_failures_are_not_empty_success(monkeypatch, capsys):
    import json
    def broken(*args): raise RuntimeError("Synthetic source unavailable")
    monkeypatch.setattr(context, "resolve_weekly_plan_provider", lambda: SimpleNamespace(name="demo", find=broken))
    monkeypatch.setattr(context, "resolve_vocabulary_provider", lambda: SimpleNamespace(name="demo", hints=broken, terms=broken))
    for args in (["weekly-plan", "2026-01-01"], ["glossary", "hints", "demo"], ["glossary", "terms", "demo"]):
        assert context.main(args) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "error" and result["error_code"] == "backend_error"
