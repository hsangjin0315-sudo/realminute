"""Synthetic meetings only: the backfill adds a label and never touches the minutes text."""
import io
import json

from realminute.job import collect_minutes_outputs, register_skill_outputs, save_user_edit_version
from realminute.purpose_backfill import parse_code, run
from test_recording import VALID_MINUTES_A


def _meeting(root, name, purpose=None):
    session = root / name
    folder = session / "minutes" / "v1"
    folder.mkdir(parents=True)
    (folder / "minutes.md").write_text(VALID_MINUTES_A, encoding="utf-8")
    if purpose:
        (folder / "meeting_purpose.txt").write_text(f"auto {purpose}\n")
    register_skill_outputs(session, collect_minutes_outputs(session), {}, None)
    (session / "notes.txt").write_text("Demo memo: agree next steps.", encoding="utf-8")
    return session


def _index(session):
    return json.loads((session / "minutes" / "index.json").read_text())


def test_parse_code_accepts_one_known_word():
    assert parse_code("progress\n") == "progress"
    assert parse_code("`cooperation`") == "cooperation"
    assert parse_code("unknown") == "unknown"
    assert parse_code("invented") is None
    assert parse_code("") is None


def test_backfill_labels_current_version_only(tmp_path):
    root = tmp_path / "recordings"
    fresh = _meeting(root, "20261001_100000_Demo_A")
    done = _meeting(root, "20261002_100000_Demo_B", purpose="research")
    busy = _meeting(root, "20261003_100000_Demo_C")
    (root / "_jobs").mkdir()
    (root / "_jobs" / "job.json").write_text(json.dumps({"session_id": busy.name, "stage": "authoring"}))
    before = (fresh / "minutes" / "v1" / "minutes.md").read_bytes()
    seen = []

    def classify(text):
        seen.append(text)
        return "progress"

    out = io.StringIO()
    results = run(root, classify, backup_dir=tmp_path / "backup", out=out)
    assert [r["status"] for r in results] == ["labelled", "already", "busy"]
    assert len(seen) == 1 and "Demo memo" in seen[0]
    meta = json.loads((fresh / "minutes" / "v1" / "meta.json").read_text())
    assert meta["meeting_purpose"] == "progress"
    assert meta["meeting_purpose_mode"] == "auto"
    assert meta["meeting_purpose_source"] == "backfill"
    index = _index(fresh)
    assert index["versions"][0]["meeting_purpose_source"] == "backfill"
    assert index["current_version"] == 1
    assert (fresh / "minutes" / "v1" / "minutes.md").read_bytes() == before
    assert (tmp_path / "backup" / fresh.name / "minutes" / "index.json").is_file()
    assert "meeting_purpose_source" not in json.loads(
        (tmp_path / "backup" / fresh.name / "minutes" / "v1" / "meta.json").read_text())
    assert _index(done)["versions"][0]["meeting_purpose"] == "research"
    # A human edit of a backfilled version is still not purpose-authored text.
    edited = save_user_edit_version(fresh, VALID_MINUTES_A + "\nHuman correction.\n", meta)
    assert edited["meeting_purpose_source"] == "backfill"
    # Output names meetings by date-time prefix only.
    assert "Demo_A" not in out.getvalue() and "20261001_100000" in out.getvalue()


def test_dry_run_and_bad_output_write_nothing(tmp_path):
    root = tmp_path / "recordings"
    session = _meeting(root, "20261001_100000_Demo_A")
    meta_before = (session / "minutes" / "v1" / "meta.json").read_bytes()
    assert run(root, lambda text: "deliberation", dry_run=True, out=io.StringIO())[0] == {
        "status": "dry_run", "code": "deliberation", "session": "20261001_100000"}
    assert run(root, lambda text: "I think it is a workshop", backup_dir=tmp_path / "b",
               out=io.StringIO())[0]["status"] == "bad_output"

    def broken(text):
        raise RuntimeError("synthetic failure")

    assert run(root, broken, backup_dir=tmp_path / "b", out=io.StringIO())[0]["status"] == "error"
    assert (session / "minutes" / "v1" / "meta.json").read_bytes() == meta_before
