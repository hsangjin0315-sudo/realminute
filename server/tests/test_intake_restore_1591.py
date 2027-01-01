"""Restore CLI reports a missing output folder instead of a traceback."""
from __future__ import annotations

import json
import struct
from pathlib import Path

from realminute import intake


def _missing_dir_http():
    def http(method, url, body=None, headers=None):
        if url.endswith("/by-session/refsess"):
            return 200, json.dumps({"items": ["item1"]}).encode()
        if url.endswith("/intake/v1/pull/item1"):
            seal = {"parts": 1, "bytes": 3, "sha256": None, "meta": {"kind": "recording"}}
            return 200, json.dumps({"seal": seal}).encode()
        if "parts-data" in url:
            return 200, struct.pack(">II", 0, 3) + b"abc"
        return 404, b"{}"
    return http


def test_restore_cli_reports_missing_output_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(intake, "intake_config",
                        lambda: {"url": "https://intake.example", "pull_token": "synthetic-token"})
    monkeypatch.setattr(intake, "Http", lambda *a, **k: _missing_dir_http())
    out = tmp_path / "no-such-dir" / "out.webm"
    assert intake.main(["restore", "refsess", "--out", str(out)]) == 1
    captured = capsys.readouterr()
    assert "복원 실패" in captured.err
    assert "no-such-dir" in captured.err
    assert not out.exists()
    assert not out.with_name(out.name + ".part").exists()
    assert not (tmp_path / "no-such-dir").exists()
