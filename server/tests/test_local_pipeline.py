import pytest



def test_rejects_playlist_before_remote_fetch(tmp_path, monkeypatch):
    import socket
    import subprocess
    from realminute import media_process
    from realminute.recording.transcribing import get_audio_creation_time
    from realminute.transcribe import get_audio_duration_sec

    local = media_process.MediaProcesses(tmp_path)
    monkeypatch.setattr(media_process, "_local", local)
    with socket.socket() as trap:
        trap.bind(("127.0.0.1", 0))
        trap.listen()
        trap.setblocking(False)
        audio = tmp_path / "audio.m3u8"
        audio.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\n"
                         f"http://127.0.0.1:{trap.getsockname()[1]}/segment.ts\n#EXT-X-ENDLIST\n")
        assert get_audio_duration_sec(audio) is None
        assert get_audio_creation_time(audio) is None
        proc = local.run(["ffmpeg", "-i", audio, "-f", "null", "-"], timeout=4,
                         stderr=subprocess.PIPE)
        assert proc.returncode != 0
        assert b"whitelist" in proc.stderr
        import pytest
        with pytest.raises(BlockingIOError):
            trap.accept()


def test_multiple_inputs_and_outputs_are_confined(tmp_path):
    import pytest
    from realminute.media_process import MediaProcesses

    local = MediaProcesses(tmp_path)
    command = ["ffmpeg", "-i", tmp_path / "a", "-i", tmp_path / "b", tmp_path / "out"]
    args = local.restricted(command)
    assert args.count("-protocol_whitelist") == args.count("-format_whitelist") == 2
    for index in (2, 4, 5):
        invalid = command.copy()
        invalid[index] = tmp_path.parent / "outside"
        with pytest.raises(ValueError):
            local.restricted(invalid)


def test_shutdown_reaps_running_model_and_refuses_new_children(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import os
    import subprocess
    import time
    import pytest
    from realminute.media_process import MediaProcesses

    local = MediaProcesses(tmp_path)
    executable = tmp_path / "whisper-cli"
    executable.write_text("#!/bin/sh\ntrap '' INT TERM\necho $$ > \"$4\"\nexec sleep 60\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
    marker = tmp_path / "started"
    command = ["whisper-cli", "-f", tmp_path / "sample", "-of", marker]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(local.run, command, check=True, timeout=70)
        try:
            for _ in range(150):
                if marker.exists() and marker.stat().st_size:
                    break
                time.sleep(.02)
            pid = int(marker.read_text())
        finally:
            local.close()
        with pytest.raises(subprocess.CalledProcessError):
            future.result(timeout=3)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        with pytest.raises(OSError):
            local.run(command, timeout=2)


def test_probe_requires_a_local_input_even_for_output_aliases(tmp_path):
    import pytest
    from realminute.media_process import MediaProcesses

    local = MediaProcesses(tmp_path)
    for source in ("-", "pipe:1", tmp_path.parent / "outside.webm"):
        with pytest.raises(ValueError):
            local.restricted(["ffprobe", "-v", "error", source])
    audio = tmp_path / "meeting.webm"
    assert local.restricted(["ffprobe", audio])[-1] == str(audio)
    for sink in ("-", "pipe:1"):
        assert local.restricted(["ffmpeg", "-i", audio, "-f", "null", sink])[-1] == sink


def test_transcribe_logs_sanitized_failure_without_paths_or_secrets(tmp_path, monkeypatch, caplog):
    import logging
    import subprocess
    import pytest
    from realminute import media_process
    from realminute.transcribe import LocalTranscriptionError, transcribe_whisper as transcribe

    secret = "sk-" + "test" * 6
    sample_path = r"C:\Users\example\Meetings\recording.webm"

    def fake_run(command, **kwargs):
        assert kwargs.get("stderr") == subprocess.PIPE
        return subprocess.CompletedProcess(
            command, 1, b"",
            f"Error opening input {sample_path}\ntoken={secret}\nInvalid data found\n".encode("utf-8"),
        )

    monkeypatch.setattr(media_process, "run", fake_run)
    with caplog.at_level(logging.WARNING, logger="realminute.transcribe"):
        with pytest.raises(LocalTranscriptionError) as info:
            transcribe(tmp_path / "audio.webm", tmp_path / "model.bin", "ko", lambda: False)
    assert info.value.stage == "ffmpeg"
    assert info.value.returncode == 1
    logged = caplog.text
    assert "stage=ffmpeg" in logged
    assert "returncode=1" in logged
    assert "Invalid data found" in logged
    assert sample_path not in logged
    assert secret not in logged
    assert "[path]" in logged
    assert "[redacted]" in logged


def test_transcribe_synthetic_webm_with_ffmpeg(tmp_path, monkeypatch):
    import contextlib
    import json
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    from realminute import media_process
    from realminute.transcribe import transcribe_whisper as transcribe

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")

    audio = tmp_path / "sample.webm"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-c:a", "libopus", "-ar", "48000", "-ac", "1", str(audio)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    work = tmp_path / "work"
    work.mkdir()
    local = media_process.MediaProcesses(tmp_path)
    seen_wav = []

    def run_with_stub_whisper(command, **kwargs):
        if command[0] == "whisper-cli":
            wav = Path(command[command.index("-f") + 1])
            seen_wav.append(wav.stat().st_size)
            out = Path(command[command.index("-of") + 1]).with_suffix(".json")
            out.write_text(json.dumps({
                "transcription": [{"offsets": {"from": 0, "to": 1000}, "text": "합성 회의 발언입니다."}]
            }), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, b"", b"")
        return local.run(command, **kwargs)

    monkeypatch.setattr(media_process, "run", run_with_stub_whisper)
    monkeypatch.setattr("realminute.transcribe.tempfile.TemporaryDirectory",
                        lambda: contextlib.nullcontext(str(work)))
    segments = transcribe(audio, tmp_path / "model.bin", "ko", lambda: False)
    assert seen_wav and seen_wav[0] > 10_000
    assert segments == [{"start_sec": 0.0, "end_sec": 1.0, "text": "합성 회의 발언입니다."}]


def test_local_whisper_carries_no_text_into_the_next_window(tmp_path, monkeypatch):
    import json
    import subprocess
    from pathlib import Path
    from realminute import media_process
    from realminute.transcribe import transcribe_whisper as transcribe

    commands = []

    def run(command, **kwargs):
        if command[0] == "whisper-cli":
            commands.append(command)
            out = Path(command[command.index("-of") + 1]).with_suffix(".json")
            out.write_text(json.dumps({"transcription": []}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(media_process, "run", run)
    transcribe(tmp_path / "audio.webm", tmp_path / "model.bin", "ko", lambda: False)
    (command,) = commands
    assert ["-mc", "0"] in [command[i:i + 2] for i in range(len(command))], command


def test_desktop_imports_without_posix_locks():
    import subprocess
    import sys
    from pathlib import Path
    from realminute import solo_server

    source = Path(solo_server.__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); sys.modules['fcntl'] = None; "
                    "from realminute import web; from realminute.solo_server import SoloServer",
                    str(source)], check=True, timeout=20)
