from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from realminute import intake
from realminute.fileio import open_session_write, write_session_bytes
from realminute.recording.manager import SessionManager

ROOT = Path(__file__).resolve().parents[2]
VALUE = "synthetic-value"
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def permissive_umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


@posix_only
def test_new_session_folders_and_files_are_owner_only(tmp_path, permissive_umask):
    session = tmp_path / "session"
    with open_session_write(session / "chunks" / "one.bin") as stream:
        stream.write(b"1")
    write_session_bytes(session / "inputs" / "attachments" / "two.txt", b"2")
    for folder in (session, session / "chunks", session / "inputs", session / "inputs" / "attachments"):
        assert mode(folder) == 0o700, folder
    assert mode(session / "chunks" / "one.bin") == 0o600
    assert mode(session / "inputs" / "attachments" / "two.txt") == 0o600


@posix_only
def test_a_new_meeting_is_closed_to_other_accounts(tmp_path, permissive_umask):
    session = SessionManager(tmp_path / "recordings").create_session(title="synthetic")
    session.append_chunk_checked(b"synthetic", 0)
    assert mode(session.session_dir) == 0o700
    files = [path for path in session.session_dir.rglob("*") if path.is_file()]
    assert session.audio_path in files and session.meta_path in files
    assert {path: mode(path) for path in files if mode(path) & 0o077} == {}


@posix_only
@pytest.mark.parametrize("write", ["open", "replace"])
def test_rewriting_a_shared_file_narrows_it(tmp_path, write):
    path = tmp_path / "metadata.json"
    path.write_bytes(b"old")
    path.chmod(0o644)
    if write == "open":
        with open_session_write(path) as stream:
            stream.write(b"new")
    else:
        write_session_bytes(path, b"new")
    assert path.read_bytes() == b"new"
    assert mode(path) == 0o600


class Sent(list):
    def __call__(self, method, url, body=None, headers=None):
        self.append((url, dict(headers or {})))
        return 200, b'{"items": []}'


@pytest.fixture
def pull(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("MINUTES_INTAKE_URL", "https://intake.example")
    monkeypatch.setenv("MINUTES_INTAKE_PULL_TOKEN", "synthetic-token")
    sent = Sent()
    monkeypatch.setattr(intake, "Http", lambda *a, **k: sent)

    def run(*args):
        return intake.main(["pull", "--backend", "http://127.0.0.1:1", *args])

    run.sent = sent
    return run


def header_file(path: Path, text: str, permission: int = 0o600) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    path.chmod(permission)
    return str(path)


def backend_headers(sent) -> list:
    return [headers for url, headers in sent if url.startswith("http://127.0.0.1:1/")]


def test_header_file_and_header_reach_the_backend_only(pull, tmp_path, capsys):
    path = header_file(tmp_path / "headers", f"# 주석\n\nX-Test-Auth: {VALUE}\r\n")
    assert pull("--header-file", path, "--header", "X-Other: plain") == 0
    assert backend_headers(pull.sent)
    for headers in backend_headers(pull.sent):
        assert headers["X-Test-Auth"] == VALUE and headers["X-Other"] == "plain"
    assert all(VALUE not in str(headers) for url, headers in pull.sent if url.startswith("https://intake.example"))
    assert VALUE not in "".join(capsys.readouterr())
    state = tmp_path / "data"
    assert all(VALUE.encode() not in p.read_bytes() for p in state.rglob("*") if p.is_file())


def test_header_alone_is_unchanged(pull):
    assert pull("--header", f"X-Test-Auth: {VALUE}") == 0
    assert backend_headers(pull.sent)[0]["X-Test-Auth"] == VALUE


def refused(pull, capsys, *args) -> str:
    assert pull(*args) == 2
    assert pull.sent == []
    out = "".join(capsys.readouterr())
    assert "--header-file" in out and VALUE not in out
    return out


@pytest.mark.parametrize("text", [
    f"X-Test-Auth {VALUE}\n",
    f": {VALUE}\n",
    "X-Test-Auth:\n",
    f"X Test: {VALUE}\n",
    f"X-Test-Auth: {VALUE}\rX-Injected: 1\n",
    f"X-Test-Auth: {VALUE}\x00\n",
    f"X-Test-Auth: {VALUE}한\n",
    f"X-Test-Auth: {VALUE}\nx-test-auth: {VALUE}\n",
    "# only a comment\n\n",
])
def test_bad_header_file_content_is_refused(pull, tmp_path, capsys, text):
    refused(pull, capsys, "--header-file", header_file(tmp_path / "headers", text))


def test_same_name_in_both_is_refused(pull, tmp_path, capsys):
    path = header_file(tmp_path / "headers", f"X-Test-Auth: {VALUE}\n")
    refused(pull, capsys, "--header-file", path, "--header", "x-test-auth: other")


def test_missing_or_non_regular_header_file_is_refused(pull, tmp_path, capsys):
    refused(pull, capsys, "--header-file", str(tmp_path / "absent"))
    refused(pull, capsys, "--header-file", str(tmp_path))


@posix_only
@pytest.mark.parametrize("permission", [0o640, 0o604, 0o620, 0o601])
def test_shared_header_file_is_refused(pull, tmp_path, capsys, permission):
    path = header_file(tmp_path / "headers", f"X-Test-Auth: {VALUE}\n", permission)
    refused(pull, capsys, "--header-file", path)


@posix_only
def test_header_file_inside_the_data_folder_is_refused(pull, tmp_path, capsys):
    inside = header_file(tmp_path / "data" / "realminute" / "headers", f"X-Test-Auth: {VALUE}\n")
    refused(pull, capsys, "--header-file", inside)
    link = tmp_path / "link"
    link.symlink_to(inside)
    refused(pull, capsys, "--header-file", str(link))


def test_desktop_bundle_and_mcp_pins_match():
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_desktop

    for name in ("python.zip", "PYTHON-THIRD-PARTY-NOTICES.txt"):
        url, digest = build_desktop.INPUTS[name]
        assert "3.13.17" in url and len(digest) == 64
    for name in ("NOTICE", "docs/local-server.md", "docs/third-party-notices.md"):
        assert "3.13.12" not in (ROOT / name).read_text(encoding="utf-8"), name
    for name in ("server/pyproject.toml", "connect/pyproject.toml", ".github/workflows/ci.yml",
                 ".github/workflows/realminute-gate.yml", "CONTRIBUTING.md"):
        path = ROOT / name
        if name == ".github/workflows/realminute-gate.yml" and not path.is_file():
            continue
        assert "mcp==1.30.0" in path.read_text(encoding="utf-8"), name


def test_self_hosting_setup_link_and_runner_password_guidance():
    text = (ROOT / "docs/self-hosting.md").read_text(encoding="utf-8")
    assert "_auth/setup-link.txt" in text
    assert "로그에는 파일 경로만 남습니다" in text
    assert "OPENCODE_SERVER_PASSWORD" in text
    assert "비밀번호를 자동으로 만들어" in text
    assert "이미 떠 있는 서버에 붙을 때는 지정한 값만 사용" in text
