import json
from pathlib import Path

from realminute.fake_models import FakeAuthoringRunner
from realminute.job import collect_minutes_outputs, register_skill_outputs
from realminute.recording import RecordingServer
from realminute import memo_lines
from realminute.recording.inputs import store_optional_inputs
from reference_consent_fixture import reference_consent_given
from test_recording import VALID_MINUTES_A


class RosterRunner(FakeAuthoringRunner):
    def _write_minutes_file(self, bundle_path):
        files = super()._write_minutes_file(bundle_path)
        vdir = Path(files[0]["path"]).parent
        (vdir / "info_update.json").write_text(json.dumps({
            "participants_text": "Demo org: Kim Lead, Lee Director",
            "evidence": "memo attendee roster",
        }, ensure_ascii=False), encoding="utf-8")
        return files


def test_revise_bundle_includes_later_memo_and_participants(tmp_path):
    runner = RosterRunner(minutes_text=VALID_MINUTES_A)
    server = RecordingServer("127.0.0.1", 0, tmp_path, authoring_runner=runner, bind=False)
    try:
        session = server.session_manager.create_session(title="Demo revise inputs")
        folder = session.session_dir / "minutes" / "v1"
        folder.mkdir(parents=True)
        (folder / "minutes.md").write_text(VALID_MINUTES_A)
        register_skill_outputs(
            session.session_dir, collect_minutes_outputs(session.session_dir), {}, None)
        session.minutes_current_version = 1
        session.bundle_path.write_text("# Synthetic transcript\n", encoding="utf-8")
        (session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [], "metadata": {}}), encoding="utf-8")
        session._save_metadata()
        store_optional_inputs(session, participants_text="Demo org: Kim Lead")
        store_optional_inputs(session, "Synthetic budget memo")
        memo_lines.merge_outside(session, [{"id": "m1", "text": "참석자: Lee Director, Budget 42 units"}])
        assert "Kim Lead" not in session.bundle_path.read_text(encoding="utf-8")
        server.job_store.create("revise_inputs", session.session_id, "minutes", {})
        server.run_revise_job(
            "revise_inputs", session.session_id, "Reflect the memo attendees", 1)
        bundle = session.bundle_path.read_text(encoding="utf-8")
        assert "Demo org: Kim Lead" in bundle
        assert "Lee Director" in bundle
        assert "Synthetic budget memo" in bundle
        record = server.job_store.load("revise_inputs")
        assert record["stage"] == "review_pending"
        assert session.participants_raw_path.read_text(encoding="utf-8") == \
            "Demo org: Kim Lead, Lee Director"
        changes = [c for c in session.to_dict()["info_changes"]
                   if c["field"] == "participants_text"]
        assert [(c["by"], c["state"]) for c in changes] == [("ai", "applied")]
        header = (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
        assert "Lee Director" in header
    finally:
        server.shutdown()
