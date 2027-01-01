import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import wave
from pathlib import Path

import pytest

from realminute import media_process, transcribe
from realminute.recording.inputs import _transcript_bundle_data
from realminute.recording.transcribing import TRANSCRIBE_STALL_DEFAULT_SEC


class Tools:
    def __init__(self, seconds, progress=None, fail=False):
        self.seconds, self.progress, self.fail = seconds, progress, fail
        self.heard, self.languages, self.done = [], [], []

    def __call__(self, command, **kwargs):
        args = [str(part) for part in command]
        if args[0] == "whisper-cli":
            if self.fail:
                return subprocess.CompletedProcess(args, 3, b"", b"model load failed")
            if self.progress:
                self.done.append(json.loads(self.progress.read_text(encoding="utf-8"))["done"])
            with wave.open(args[args.index("-f") + 1], "rb") as part:
                self.heard.append(part.getnframes())
            self.languages.append(args[args.index("-l") + 1])
            rows = [{"offsets": {"from": 0, "to": 500}, "text": f"발언 {len(self.heard)}"},
                    {"offsets": {"from": 500, "to": 900}, "text": "[음악]"}]
            Path(args[args.index("-of") + 1] + ".json").write_text(
                json.dumps({"transcription": rows}), encoding="utf-8")
        elif args[-1].endswith("input.wav"):
            with wave.open(args[-1], "wb") as out:
                out.setparams((1, 2, 100, 0, "NONE", "not compressed"))
                out.writeframes(bytes(int(200 * self.seconds)))
        else:
            assert args[0] in ("ffmpeg", "ffprobe"), args
        return subprocess.CompletedProcess(args, 0, "" if kwargs.get("text") else b"",
                                           "" if kwargs.get("text") else b"")


@pytest.fixture
def meeting(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("the local recogniser reached outside")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(transcribe.GeminiTranscribeClient, "transcribe", refuse)
    monkeypatch.setattr(transcribe.GeminiTranscribeClient, "transcribe_llm", refuse)
    monkeypatch.setattr(transcribe, "extract_custom_vocabulary", refuse)
    monkeypatch.setattr(transcribe, "WHISPER_PART_SEC", 1)
    (tmp_path / "speech.webm").write_bytes(b"synthetic")
    return tmp_path


def run(folder, **options):
    return transcribe.run_transcription_pipeline(
        folder / "speech.webm", model="model.bin", engine="whisper", output_md=folder / "bundle.md",
        output_json=folder / "bundle.json", **options)


def test_whisper_transcribes_part_by_part_and_reports_each_part(meeting, monkeypatch):
    progress = meeting / "progress.json"
    tools = Tools(2.5, progress)
    monkeypatch.setattr(media_process, "run", tools)
    monkeypatch.setenv("AX_TRANSCRIBE_PROGRESS_FILE", str(progress))

    run(meeting)

    assert tools.heard == [100, 100, 50]
    assert tools.done == [0, 1, 2]
    assert json.loads(progress.read_text(encoding="utf-8"))["done"] == 3
    data = _transcript_bundle_data((meeting / "bundle.json").read_bytes())
    assert [(row["start_sec"], row["start"], row["text"]) for row in data["segments"]] == [
        (0.0, "00:00", "발언 1"), (1.0, "00:01", "발언 2"), (2.0, "00:02", "발언 3")]
    assert data["metadata"]["engine"] == "whisper"
    assert "발언 3" in (meeting / "bundle.md").read_text(encoding="utf-8")


def test_a_part_at_the_total_time_limit_pace_ends_before_the_stall_watchdog():
    four_times_real_time = 4
    assert transcribe.WHISPER_PART_SEC * four_times_real_time < TRANSCRIBE_STALL_DEFAULT_SEC


@pytest.mark.parametrize("languages, heard", [(None, "ko"), (["en"], "en"), (["ko", "mn"], "auto"),
                                             (["ky"], "auto")])
def test_whisper_hears_the_meeting_language(meeting, monkeypatch, languages, heard):
    tools = Tools(0.5)
    monkeypatch.setattr(media_process, "run", tools)

    run(meeting, languages=languages)

    assert tools.languages == [heard]


def cli(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["transcribe", "transcribe", *args])
    return transcribe.main()


def test_whisper_without_a_model_file_is_refused(meeting, monkeypatch, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli(monkeypatch, "--audio", str(meeting / "speech.webm"), "--engine", "whisper")
    assert stopped.value.code == 2
    assert "--model" in capsys.readouterr().err


def test_a_whisper_failure_ends_the_command_with_its_cause(meeting, monkeypatch, capsys):
    monkeypatch.setattr(media_process, "run", Tools(1, fail=True))

    code = cli(monkeypatch, "--audio", str(meeting / "speech.webm"), "--engine", "whisper",
               "--model", "model.bin", "--output-json", str(meeting / "bundle.json"))

    assert code == 1
    assert "whisper-cli exit 3" in capsys.readouterr().out
    assert not (meeting / "bundle.json").exists()


@pytest.mark.parametrize("receipt, expected, reusable", [
    ("whisper-cli", "transcribe", True), ("gemini", "transcribe", True), ("gemini", "llm", True),
    ("whisper", "llm", True), ("transcribe", "transcribe", True), ("llm", "llm", True),
    ("transcribe", "llm", False), ("llm", "transcribe", False), ("other", "transcribe", False),
])
def test_old_local_receipts_stay_readable(receipt, expected, reusable):
    assert transcribe.receipt_engine_matches(receipt, expected) is reusable


FAKE_TOOL = """
import json, os, sys, time, wave
args = sys.argv[1:]
if os.path.basename(sys.argv[0]) == "whisper-cli":
    if os.environ.get("HANG"):
        open(os.environ["HANG"], "w").close()
        time.sleep(60)
    out = args[args.index("-of") + 1] + ".json"
    row = {"offsets": {"from": 0, "to": 500}, "text": "합성 발언"}
    open(out, "w", encoding="utf-8").write(json.dumps({"transcription": [row]}))
elif args[-1].endswith("input.wav"):
    with wave.open(args[-1], "wb") as out:
        out.setparams((1, 2, 100, 0, "NONE", "not compressed"))
        out.writeframes(bytes(200))
"""


def command_line(tmp_path, **env):
    tools, temp = tmp_path / "bin", tmp_path / "tmp"
    tools.mkdir()
    temp.mkdir()
    for name in ("ffmpeg", "ffprobe", "whisper-cli"):
        (tools / name).write_text(f"#!{sys.executable}\n{FAKE_TOOL}", encoding="utf-8")
        (tools / name).chmod(0o755)
    (tmp_path / "speech.webm").write_bytes(b"synthetic")
    command = [sys.executable, "-m", "realminute.transcribe", "transcribe", "--engine", "whisper",
               "--model", "model.bin", "--audio", str(tmp_path / "speech.webm"),
               "--output-json", str(tmp_path / "bundle.json")]
    env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}", TMPDIR=str(temp),
               PYTHONPATH=str(Path(transcribe.__file__).resolve().parents[1]), **env)
    return command, env, temp


@pytest.mark.skipif(os.name == "nt", reason="the stand-in tools are scripts")
def test_the_command_runs_the_tools_on_the_path(tmp_path):
    command, env, _ = command_line(tmp_path)

    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stdout + done.stderr
    data = json.loads((tmp_path / "bundle.json").read_text(encoding="utf-8"))
    assert [row["text"] for row in data["segments"]] == ["합성 발언"]


@pytest.mark.skipif(os.name == "nt", reason="stopping sends a POSIX signal")
def test_a_stopped_command_leaves_no_audio_behind(tmp_path):
    hearing = tmp_path / "hearing"
    command, env, temp = command_line(tmp_path, HANG=str(hearing))
    process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not hearing.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        assert list(temp.rglob("*.wav"))
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert list(temp.rglob("*.wav")) == []
