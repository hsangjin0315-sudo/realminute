"""Shared test setup for the RealMinute server package.

- Tests never touch real data: the glossary store and XDG data home point at a temporary folder.
- `realminute.job` reads its host settings when it is imported. Tests run against a synthetic host
  repository whose minutes skill (`.agents/skills/meeting-minutes-pipeline/`) holds short stand-in
  files, so prompts, attachments and skill digests have something real to point at.
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_ROOT = Path(tempfile.mkdtemp(prefix="realminute-tests-"))
atexit.register(shutil.rmtree, _ROOT, True)

_HOST = _ROOT / "host"
_SKILL = _HOST / ".agents" / "skills" / "meeting-minutes-pipeline"
(_SKILL / "references").mkdir(parents=True)
(_HOST / ".git").mkdir()
for rel, text in {
    "SKILL.md": "# meeting-minutes-pipeline (test stand-in)\n\nWrite the minutes from the transcript.\n",
    "references/meeting-master-schema.md": "# Minutes schema (test stand-in)\n",
    "references/writing-guide.md": "# Writing guide (test stand-in)\n",
    "references/review-checklist.md": "# Review checklist (test stand-in)\n",
}.items():
    (_SKILL / rel).write_text(text, encoding="utf-8")

# Tests never reach a real model by default (#450): the review runner's
# production default is the real Codex adapter, so a test that drives the
# pipeline without pinning a fake runner would invoke the real model.
# Fail closed here — the default resolves to the passed-in (fake) runner —
# unless MINUTES_ALLOW_REAL_MODEL=1 explicitly opts in.
if os.environ.get("MINUTES_ALLOW_REAL_MODEL") != "1":
    os.environ["MINUTES_REVIEW_RUNNER"] = ""
    _job = sys.modules.get("realminute.job")
    if _job is not None and getattr(_job, "MINUTES_REVIEW_RUNNER", "") != "":
        _job.MINUTES_REVIEW_RUNNER = ""

os.environ["MINUTES_REPO_ROOT"] = str(_HOST)
# The pre-transcription worker would otherwise start with every test server; its own tests turn it on.
os.environ["MINUTES_PRETRANSCRIBE"] = "0"
os.environ["MINUTES_GLOSSARY_DIR"] = str(_ROOT / "glossary")
os.environ["XDG_DATA_HOME"] = str(_ROOT / "xdg-data")
# Tests never use the live server port: a test-spawned `opencode serve` once outlived the run on
# the production port with no login and broke every model call. Port 1 cannot be bound or reached.
os.environ["OPENCODE_SERVE_PORT"] = "1"
os.environ["MINUTES_VERIFIED_FILE_ENGINES"] = "claude codex opencode-run opencode-serve"
for name in ("MINUTES_SEARCH_CLI", "MINUTES_AGENT_DIR", "MINUTES_HOSTED_MODE", "MINUTES_SEARCH_TOOL_CMD"):
    os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def _fake_engines_pass_the_read_check(request, monkeypatch):
    """Fake engines read no files."""
    if request.node.get_closest_marker("real_opencode_check"):
        return
    job = sys.modules.get("realminute.job")
    if job is not None:
        for runner in (job.OpencodeAuthoringAdapter, job.OpencodeServerRunner):
            monkeypatch.setattr(runner, "_applies_read_rules", lambda self, *args: True)
        monkeypatch.setattr(job.OpencodeAuthoringAdapter, "_started_on_copy", lambda self, *args: True)


@pytest.fixture(autouse=True)
def _glossary_layer_settings_stay_in_their_test(monkeypatch):
    from realminute import glossary_layers

    for name in ("_enabled", "_admins", "_inactive", "_people", "_root"):
        monkeypatch.setattr(glossary_layers, name, getattr(glossary_layers, name))


from realminute.recording import RecordingServer  # noqa: E402

RecordingServer.always_needs_press = False

_servers: list = []
_init_server = RecordingServer.__init__


def _tracked_init(self, *args, **kwargs):
    _init_server(self, *args, **kwargs)
    _servers.append(self)


RecordingServer.__init__ = _tracked_init


@pytest.fixture(autouse=True, scope="module")
def _stop_server_threads():
    """server_close() leaves the worker threads, and one process allows only about 2000."""
    made_before = len(_servers)
    yield
    while len(_servers) > made_before:
        _servers.pop().shutdown()
