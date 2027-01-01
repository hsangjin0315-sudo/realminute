import json

import pytest

from realminute import job


def save(path, text):
    return job.save_minutes_version(path, text, {}, None, [], "review_pending")


def test_local_versions_survive_reopen_and_refuse_redirect(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "recordings"
    monkeypatch.setattr(job, "local_index_root", root)
    session = root / "회의"
    assert save(session, "처음")["version"] == 1
    assert save(session, "수정")["version"] == 2
    assert save(session, "수정")["version"] == 2
    minutes = session / "minutes"
    assert json.loads((minutes / "index.json").read_bytes())["current_version"] == 2
    assert (minutes / "v1/minutes.md").read_text(encoding="utf-8") == "처음"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "redirect").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        save(root / "redirect", "금지")
    assert not (outside / "minutes/index.json").exists()
