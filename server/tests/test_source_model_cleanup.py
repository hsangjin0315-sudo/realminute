import hashlib
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from realminute import source_model


@pytest.fixture
def model_files(tmp_path):
    incoming = tmp_path / "approved.gguf"
    incoming.write_bytes(b"approved")
    target = tmp_path / "models" / source_model.MODEL_NAME
    target.parent.mkdir()
    target.write_bytes(b"previous")
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"resume")
    return incoming, target, part, hashlib.sha256(b"approved").hexdigest()


@pytest.mark.parametrize("staging,partial", [(True, False), (False, True), (True, True)])
def test_verified_import_survives_cleanup_errors(model_files, monkeypatch, caplog, staging, partial):
    incoming, target, part, pin = model_files

    def locked(*args, **kwargs):
        raise PermissionError("private path")

    if staging:
        monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", locked)
    if partial:
        monkeypatch.setattr(Path, "unlink", locked)
    assert source_model.import_file(incoming, target.parent, pin) == target
    assert target.read_bytes() == incoming.read_bytes() == b"approved"
    assert (part.read_bytes() if part.exists() else None) == (b"resume" if partial else None)
    assert len(set(caplog.messages)) == staging + partial
    assert "private path" not in caplog.text and str(target.parent) not in caplog.text


def test_cleanup_error_preserves_replace_error_and_previous_files(model_files):
    incoming, target, part, pin = model_files
    with (patch.object(os, "replace", side_effect=PermissionError("replace failed")),
          patch.object(tempfile.TemporaryDirectory, "cleanup", side_effect=OSError("cleanup failed")),
          pytest.raises(PermissionError, match="replace failed")):
        source_model.import_file(incoming, target.parent, pin)
    assert target.read_bytes() == b"previous"
    assert part.read_bytes() == b"resume"
    assert incoming.read_bytes() == b"approved"
