"""Regression test for #628: re-registering older skill outputs after a
data-dir move must not revert current minutes to the older version."""
import json
import shutil

from realminute import job
from realminute.job import register_skill_outputs

V1 = (
    "# Example weekly sync\n- Example project sync\n\n"
    "## 회의 개요\n- 목적: Example reason\n\n"
    "## 주요 결정사항 및 합의사항\n- Example decision\n\n"
    "## 향후 계획\n- Example next step\n"
)
V2 = V1 + "\n추가된 결정 사항 기록.\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


def _collected_for(version, text):
    return [{"version": version, "name": "minutes.md",
             "sha256": job.sha256_text(text)}]


def _index_of(session_dir):
    return json.loads(
        (session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))


def test_reregister_older_outputs_after_move_preserves_current(tmp_path):
    sdir = tmp_path / "sessionA"
    (sdir / "minutes" / "v1").mkdir(parents=True)
    (sdir / "minutes" / "v1" / "minutes.md").write_text(V1, encoding="utf-8")
    (sdir / "minutes" / "v2").mkdir(parents=True)
    (sdir / "minutes" / "v2" / "minutes.md").write_text(V2, encoding="utf-8")

    r1 = register_skill_outputs(sdir, _collected_for(1, V1), PROFILE, "2026-10-20")
    assert r1 and r1[0]["version"] == 1
    r2 = register_skill_outputs(sdir, _collected_for(2, V2), PROFILE, "2026-10-20")
    assert r2 and r2[0]["version"] == 2
    assert _index_of(sdir)["current_version"] == 2

    # control: in-place re-register of v1 is idempotent
    r1b = register_skill_outputs(sdir, _collected_for(1, V1), PROFILE, "2026-10-20")
    assert r1b[0] == r1[0]
    assert _index_of(sdir)["current_version"] == 2

    # migration: backup restored to a new location
    moved = tmp_path / "restored" / "sessionA"
    moved.parent.mkdir(parents=True)
    shutil.move(str(sdir), str(moved))

    # delayed duplicate delivery of v1 outputs re-registered at new location
    r1c = register_skill_outputs(moved, _collected_for(1, V1), PROFILE, "2026-10-20")
    assert r1c and r1c[0]["version"] == 1
    assert r1c[0] == r1[0]
    idx = _index_of(moved)
    assert idx["current_version"] == 2
    assert [v["version"] for v in idx["versions"]] == [1, 2]
