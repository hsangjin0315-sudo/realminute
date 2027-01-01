import os

import pytest

from realminute import media_process
from realminute.transcribe import whisper_language


@pytest.mark.parametrize("selected, expected", [("ko", "ko"), ("en", "en"), ("ko-mn", "auto"), ("ky", "auto")])
def test_whisper_selection(selected, expected):
    assert whisper_language(selected) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX process fixture")
def test_cancelling_model_reaps_only_that_process(tmp_path, monkeypatch):
    cli = tmp_path / "whisper-cli"
    cli.write_text('#!/bin/sh\necho $$ > "$4"\nexec sleep 30\n')
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
    marker = tmp_path / "running"
    local = media_process.MediaProcesses(tmp_path)
    with pytest.raises(InterruptedError):
        local.run(["whisper-cli", "-f", tmp_path / "a", "-of", marker], timeout=4, should_cancel=marker.exists)
    with pytest.raises(ChildProcessError):
        os.waitpid(int(marker.read_text()), os.WNOHANG)
    cli.write_text("#!/bin/sh\nexit 0\n")
    assert local.run(["whisper-cli", "-f", tmp_path / "b", "-of", marker], timeout=4).returncode == 0
