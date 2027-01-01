from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import shutil
import threading
from pathlib import Path
from unittest import mock

import pytest

from opencode_rules import agents as agents_of, decision
from realminute import desktop_cli, job, model_guard
from realminute.recording.pipeline import _session_extra_inputs
from realminute.recording.session import RecordingSession
from test_job_server_runner import (
    QUESTION_ID, SESSION_ID, ServerRunnerTestBase, busy, idle,
)
from test_model_file_exposure import (
    CHECKOUT, PROFILE, SECRET, claude_author, codex_review, fake_cli, needs_claude, needs_codex,
    in_copy, put, read_call, shell, wiki, world as world, write_call,
)
from test_restart_authoring_interrupted_768 import DEAD_PID, _quiet_server, _restart_over_same_dir

WORK = model_guard.WORK_DIR
BUNDLE = "meeting_input_bundle.md"


def tree(folder: Path) -> dict:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*")) if path.is_file() and not path.is_symlink()
    }


def meeting(root: Path) -> Path:
    session = root / "회의 폴더 (synthetic)"
    put(session / BUNDLE, "BUNDLEMARK\n")
    put(session / "transcription_bundle.json", '{"metadata": {}, "segments": []}')
    put(session / "notes.txt", "NOTEMARK\n")
    put(session / "audio.webm", "RECORDINGMARK\n")
    return session


@pytest.fixture
def session(tmp_path):
    return meeting(tmp_path)


def publish_twin(session: Path, name: str) -> None:
    (session / ".transcript-publication").mkdir(exist_ok=True)
    os.link(session / name, session / ".transcript-publication" / name)


PLACES = ("inputs", "inputs/attachments", "inputs/.staging", "chunks", "playback", "derived", "")
KINDS = ("plain", "symlink", "hardlink", "folder")
NAMES = ("a.txt", "a.webm", "a.WebM", "a.opus", "a.3GP")


@pytest.mark.parametrize("place,kind,name", list(itertools.product(PLACES, KINDS, NAMES)))
def test_only_plain_text_inputs_are_copied(session, tmp_path, place, kind, name):
    target = session / place / name
    target.parent.mkdir(parents=True, exist_ok=True)
    outside = put(tmp_path / "outside" / "secret", SECRET)
    if kind == "plain":
        target.write_text("MARK", encoding="utf-8")
    elif kind == "symlink":
        target.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, target)
    else:
        put(target / "inner.txt", "INNER")
    copied = {
        ("inputs", "plain", "a.txt"), ("inputs/attachments", "plain", "a.txt"),
        ("inputs", "folder", "a.txt"), ("inputs/attachments", "folder", "a.txt"),
        ("inputs", "folder", "a.webm"), ("inputs/attachments", "folder", "a.webm"),
        ("inputs", "folder", "a.WebM"), ("inputs/attachments", "folder", "a.WebM"),
        ("inputs", "folder", "a.opus"), ("inputs/attachments", "folder", "a.opus"),
        ("inputs", "folder", "a.3GP"), ("inputs/attachments", "folder", "a.3GP"),
    }
    with model_guard.model_inputs(session, session / BUNDLE) as work:
        files = tree(work)
    expected = {BUNDLE, "transcription_bundle.json", "notes.txt"}
    if (place, kind, name) in copied:
        expected.add(f"{place}/{name}" if kind == "plain" else f"{place}/{name}/inner.txt")
    assert set(files) == expected
    assert not (session / WORK).exists()


@pytest.mark.parametrize("name", (BUNDLE, "transcription_bundle.json"))
def test_a_publication_twin_of_a_bundle_is_copied(session, name):
    publish_twin(session, name)
    with model_guard.model_inputs(session, session / BUNDLE) as work:
        assert (work / name).read_bytes() == (session / name).read_bytes()
        assert (work / name).stat().st_nlink == 1


def test_the_search_reference_and_old_receipt_are_copied(session):
    put(session / "search-reference.md", "SEARCH")
    put(session / "gate_receipt.json", "{}")
    with model_guard.model_inputs(session, session / BUNDLE) as work:
        assert {"search-reference.md", "gate_receipt.json"} <= set(tree(work))


def outside_file(session: Path) -> Path:
    return put(session.parent / "outside" / "secret.txt", SECRET)


def bundle_symlink(session, name):
    (session / name).unlink()
    (session / name).symlink_to(outside_file(session))


def bundle_dangling(session, name):
    (session / name).unlink()
    (session / name).symlink_to(session.parent / "missing")


def bundle_hardlink(session, name):
    (session / name).unlink()
    os.link(outside_file(session), session / name)


def minutes_symlink(session, _name):
    (session / "minutes" / "v1").mkdir(parents=True, exist_ok=True)
    (session / "minutes" / "v1" / "link.md").symlink_to(session / "audio.webm")


def minutes_hardlink(session, _name):
    (session / "minutes" / "v1").mkdir(parents=True, exist_ok=True)
    os.link(session / "audio.webm", session / "minutes" / "v1" / "audio.md")


def minutes_folder_link(session, _name):
    (session / "elsewhere").mkdir()
    (session / "minutes").symlink_to(session / "elsewhere")


ATTACKS = [
    *((attack, name) for attack in (bundle_symlink, bundle_dangling, bundle_hardlink)
      for name in (BUNDLE, "transcription_bundle.json")),
    (minutes_symlink, ""), (minutes_hardlink, ""), (minutes_folder_link, ""),
]
RUNNERS = ("opencode run", "claude", "codex", "opencode server", "opencode reply")


@pytest.fixture
def engines(tmp_path, monkeypatch):
    log = tmp_path / "engine-ran"
    script = tmp_path / "bin"
    script.mkdir()
    for name in ("opencode", "claude", "codex"):
        program = script / name
        program.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$PWD\" >> '{log}'\nfind . -type f >> '{log}.files'\n", encoding="utf-8")
        program.chmod(0o755)
    monkeypatch.setattr(desktop_cli, "locked_review_catalog", lambda *args: "{}")
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(tmp_path / "agent"))
    (tmp_path / "agent" / ".git").mkdir(parents=True)
    return script, log


class FakeClient:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append(name)
            raise AssertionError(f"the engine was reached: {name}")
        return call


def run_runner(label: str, session: Path, engines, tmp_path) -> dict:
    script, log = engines
    bundle = session / BUNDLE
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    meta = {"title": "t"}
    if label == "claude":
        cli = str(script / "claude")
        adapter = job.ClaudeAuthoringAdapter(claude_bin=cli, skill_files=skills)
        argv = job.build_claude_authoring_argv(bundle, PROFILE, meta, session, skill_files=skills, claude_bin=cli)
        return adapter.run(argv, bundle, PROFILE)
    if label == "codex":
        put(session / "minutes" / "v1" / "minutes.md", "# t\n")
        adapter = job.CodexReviewAdapter(
            codex_bin=str(script / "codex"), skill_files=skills, review_skill_files=skills)
        return adapter.review(bundle, PROFILE, meta, {"version": 1, "files": []})
    cli = str(script / "opencode")
    argv = job.build_authoring_argv(bundle, PROFILE, meta, session, skill_files=skills, opencode_bin=cli)
    if label == "opencode run":
        return job.OpencodeAuthoringAdapter(opencode_bin=cli, skill_files=skills).run(argv, bundle, PROFILE)
    runner = job.OpencodeServerRunner(opencode_bin=cli, skill_files=skills)
    client = FakeClient()
    with mock.patch.object(runner, "ensure_server", return_value=client), \
            mock.patch.object(runner, "_uses_input_copy", return_value=True):
        if label == "opencode server":
            result = runner.run(argv, bundle, PROFILE)
        else:
            result = runner.resume(bundle, PROFILE, meta, [{"id": "frm_1#0", "answer": "a"}], "ses_1")
    assert not client.calls, client.calls
    return result


@pytest.mark.parametrize("label", RUNNERS)
@pytest.mark.parametrize("attack,name", ATTACKS, ids=[f"{a.__name__}-{n}" for a, n in ATTACKS])
def test_a_link_stops_the_run_before_the_model(session, tmp_path, engines, label, attack, name):
    attack(session, name)
    result = run_runner(label, session, engines, tmp_path)
    assert not result["ok"]
    early = label == "codex" and attack is minutes_folder_link
    assert ("작성본 파일 경로" if early else "연결 파일") in result["error"], result
    assert not engines[1].exists()
    assert not (session / WORK).exists()
    assert (session / "audio.webm").read_text(encoding="utf-8") == "RECORDINGMARK\n"


@pytest.mark.parametrize("label", ("opencode run", "claude", "codex"))
def test_the_engine_runs_on_the_copy(session, tmp_path, engines, label):
    publish_twin(session, "transcription_bundle.json")
    before = tree(session)
    run_runner(label, session, engines, tmp_path)
    folder = Path(engines[1].read_text(encoding="utf-8").strip())
    if label == "opencode run":
        assert folder.resolve() == (session / WORK / "agent").resolve()
    else:
        assert folder.resolve() == (session / WORK).resolve()
        listed = Path(f"{engines[1]}.files").read_text(encoding="utf-8").split()
        assert f"./{BUNDLE}" in listed and "./audio.webm" not in listed
    assert not (session / WORK).exists()
    assert {name: digest for name, digest in tree(session).items() if name in before} == before


def test_a_leftover_save_pair_is_preserved_and_explains_recovery(session):
    saved = put(session / "minutes" / "v1" / "minutes.md", "# saved\n")
    leftover = saved.with_name(".minutes-0011.tmp")
    os.link(saved, leftover)
    with pytest.raises(model_guard.ModelInputsRefused, match="임시 파일만 지운 뒤"):
        with model_guard.model_inputs(session, session / BUNDLE):
            pass
    assert saved.read_text(encoding="utf-8") == "# saved\n" and leftover.exists()


def test_a_temporary_name_of_a_recording_still_refuses(session):
    (session / "minutes").mkdir()
    os.link(session / "audio.webm", session / "minutes" / ".x.tmp")
    with pytest.raises(model_guard.ModelInputsRefused):
        with model_guard.model_inputs(session, session / BUNDLE):
            pass
    assert (session / "audio.webm").exists()


def test_a_full_disk_stops_the_run_and_keeps_the_meeting(session):
    before = tree(session)
    with mock.patch.object(model_guard, "write_session_bytes", side_effect=OSError(28, "No space left")):
        with pytest.raises(model_guard.ModelInputsRefused, match="저장 공간"):
            with model_guard.model_inputs(session, session / BUNDLE):
                pass
    assert tree(session) == before and not (session / WORK).exists()


def test_a_deleted_meeting_is_not_recreated(tmp_path):
    with pytest.raises(model_guard.ModelInputsRefused):
        with model_guard.model_inputs(tmp_path / "gone", tmp_path / "gone" / BUNDLE):
            pass
    assert not (tmp_path / "gone").exists()


def test_a_previous_copy_is_replaced(session):
    old = put(session / WORK / "obsolete.md", "old copy")
    with model_guard.model_inputs(session, session / BUNDLE) as work:
        assert not old.exists()
        assert (work / BUNDLE).read_text(encoding="utf-8") == "BUNDLEMARK\n"


def test_a_link_at_the_copy_location_is_refused(session, tmp_path):
    target = put(tmp_path / "separate" / "terms.txt", "keep")
    work = session / WORK
    work.symlink_to(target.parent)
    with pytest.raises(model_guard.ModelInputsRefused, match="연결 파일"):
        with model_guard.model_inputs(session, session / BUNDLE):
            pytest.fail("the link must not be used for input copies")
    assert work.is_symlink() and target.read_text(encoding="utf-8") == "keep"


def test_a_late_run_does_not_remove_the_next_runs_copy(session):
    first = model_guard.model_inputs(session, session / BUNDLE)
    first.__enter__()
    second = model_guard.model_inputs(session, session / BUNDLE)
    work = second.__enter__()
    first.__exit__(None, None, None)
    assert (work / BUNDLE).read_text(encoding="utf-8") == "BUNDLEMARK\n"
    second.__exit__(None, None, None)
    assert not work.exists()


def test_concurrent_runs_leave_no_copy_behind(session):
    failures = []

    def run():
        try:
            with model_guard.model_inputs(session, session / BUNDLE):
                pass
        except model_guard.ModelInputsRefused:
            pass
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures and not (session / WORK).exists()


@pytest.mark.parametrize("ending", ("success", "failure", "timeout", "cancel"))
def test_the_copy_goes_and_written_minutes_stay(session, tmp_path, ending):
    put(session / "minutes" / "v1" / "minutes.md", "# old\n")
    before = tree(session)
    wrote = session / "minutes" / "v2" / "minutes.md"
    tail = {"success": "", "failure": "raise SystemExit(1)\n",
            "timeout": "time.sleep(30)\n", "cancel": "time.sleep(30)\n"}[ending]
    cli = tmp_path / "claude"
    cli.write_text(
        "#!/usr/bin/env python3\nimport pathlib, re, sys, time\n"
        "target = re.search(r'회의록은 (.*?) 에, 질문은', sys.argv[2]).group(1)\n"
        "out = pathlib.Path(target) / 'v2'; out.mkdir(parents=True)\n"
        "(out / 'minutes.md').write_text('# new\\n', encoding='utf-8')\n" + tail, encoding="utf-8")
    cli.chmod(0o755)
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    adapter = job.ClaudeAuthoringAdapter(claude_bin=str(cli), skill_files=skills, timeout=3)
    argv = job.build_claude_authoring_argv(
        session / BUNDLE, PROFILE, {"title": "t"}, session, skill_files=skills, claude_bin=str(cli))
    cancel = (lambda: wrote.exists()) if ending == "cancel" else None
    adapter.run(argv, session / BUNDLE, PROFILE, should_cancel=cancel)
    assert not (session / WORK).exists()
    assert wrote.read_text(encoding="utf-8") == "# new\n"
    assert [item["version"] for item in job.collect_minutes_outputs(session)] == [1, 2]
    assert {name: tree(session).get(name) for name in before} == before


def test_restarting_registers_the_file_written_before_interruption(tmp_path):
    server = _quiet_server(tmp_path)
    try:
        session = server.session_manager.create_session(title="Synthetic restart")
        session.stop(duration_seconds=60)
        server.job_store.create("synthetic", session.session_id, "minutes", {"mode": "live"})
        server._begin_authoring("synthetic", session, owner_pid=DEAD_PID)
        put(session.bundle_path, "Synthetic transcript")
        with model_guard.model_inputs(session.session_dir, session.bundle_path):
            prompt = job.build_authoring_argv(session.bundle_path, PROFILE, {}, session.session_dir)[2]
            output = Path(re.search(r"회의록은 (.*?) 에, 질문은", prompt).group(1))
            original = put(output / "v1" / "minutes.md", "# Synthetic decision\n")
    finally:
        server.shutdown()
    restarted = _restart_over_same_dir(tmp_path, [])
    try:
        index = job._load_minutes_index(session.session_dir / "minutes")
        assert index["current_version"] == 1
        assert [version["version"] for version in index["versions"]] == [1]
        assert original.read_text(encoding="utf-8") == "# Synthetic decision\n"
    finally:
        restarted.shutdown()


def builders(session: Path, skills, **extra):
    common = dict(skill_files=skills)
    review = ((), 1, 2)
    bundle = session / BUNDLE
    meta = {"title": "t"}
    return {
        "opencode write": job.build_authoring_argv(bundle, PROFILE, meta, session, **common),
        "opencode review": job.build_review_argv(bundle, PROFILE, meta, session, *review, **common),
        "claude write": job.build_claude_authoring_argv(bundle, PROFILE, meta, session, **common),
        "claude review": job.build_claude_review_argv(bundle, PROFILE, meta, session, *review, **common),
        "codex review": job.build_codex_review_argv(bundle, PROFILE, meta, session, *review, **common),
    }


def prompt_of(label: str, argv: list) -> str:
    return argv[-1] if label == "codex review" else argv[2]


@pytest.mark.parametrize("linked", (False, True), ids=("plain folder", "linked folder"))
def test_commands_grant_the_copy_and_minutes_only(tmp_path, linked):
    session = meeting(tmp_path / "real")
    if linked:
        (tmp_path / "link").symlink_to(session.parent)
        session = tmp_path / "link" / session.name
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    real = session.resolve()
    commands = builders(session, skills)
    for label, argv in commands.items():
        prompt = prompt_of(label, argv)
        attached = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-f"]
        said = prompt + "\n" + "\n".join(attached)
        assert f"{real}/{WORK}/{BUNDLE}" in said, (label, said)
        assert f"{real}/{WORK}/transcription_bundle.json" in said or label.startswith("claude"), label
        for name in (BUNDLE, "transcription_bundle.json", "notes.txt"):
            assert f"{real}/{name}" not in said and f"{session}/{name}" not in said, (label, name)
        assert f"{real}/minutes/pending_questions.json" in prompt, label
        assert WORK in prompt and "적지 마라" in prompt, label
        if label.startswith("claude"):
            settings = json.loads(argv[argv.index("--settings") + 1])["permissions"]
            added = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
            assert str(real / "minutes") in added and str(real) not in added
            assert [rule for rule in settings["allow"] if rule.startswith("Edit(")] == [
                f"Edit(/{real}/minutes/**)"]
            assert not [rule for rule in settings["allow"] if str(real) in rule and "minutes" not in rule]
        if label == "codex review":
            table = next(item for item in argv if item.startswith("permissions.minutes.filesystem="))
            assert f'"{real}/{WORK}"="read"' in table and f'"{real}/minutes"="write"' in table
            assert f'"{real}"=' not in table
            assert argv[argv.index("-C") + 1] == f"{real}/{WORK}"


@pytest.mark.parametrize("label,message", [
    ("resume", job.build_resume_message([{"id": "q1", "answer": "a"}])),
    ("revise", job.build_revise_message("고쳐 주세요", 1, 2)),
])
def test_follow_up_messages_name_the_absolute_output(session, tmp_path, label, message):
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    for build in (job.build_authoring_argv, job.build_claude_authoring_argv):
        argv = build(session / BUNDLE, PROFILE, {"title": "t"}, session,
                     skill_files=skills, message_override=message)
        assert f"{session.resolve()}/minutes/ 에" in argv[2], (label, argv[2])


def test_no_instruction_names_the_old_question_file(session):
    texts = [
        job.SKILL_AGENT_PROMPT, job.REVIEW_AGENT_PROMPT,
        job.build_prompt_text(PROFILE, {"title": "t"}, 1, session_dir=session),
        job.build_review_prompt_text(PROFILE, {"title": "t"}, 1, 2, session_dir=session),
        job.build_resume_message([{"id": "q", "answer": "a"}]),
        job.build_resume_message([{"id": "q", "answer": "a"}], 1, 2, session),
        job.build_unwritten_continue_message(session, 1),
        job.build_revise_message("x", 1, 2),
        *(path.read_text(encoding="utf-8")
          for path in (CHECKOUT / ".agents" / "skills" / "meeting-minutes-pipeline").rglob("*.md")),
    ]
    assert not [text for text in texts if re.search(r"(?<!minutes/)pending_questions\.json", text)]


@pytest.mark.parametrize("name", ("extra.opus", "extra.M4B", "extra.mkv", "extra.webm"))
def test_authoring_commands_drop_a_recording_attachment(session, tmp_path, name):
    recording = put(session / "inputs" / "attachments" / name, "R")
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    for build in (job.build_authoring_argv, job.build_claude_authoring_argv):
        argv = build(session / BUNDLE, PROFILE, {"title": "t"}, session,
                     skill_files=skills, extra_inputs=(recording,))
        assert not [arg for arg in argv if name in arg]


def test_only_approved_files_can_be_attached_from_the_meeting(session, tmp_path):
    private = put(session / "chunks" / "private.txt", SECRET)
    hidden = put(session / "inputs" / ".staging" / "unfinished.txt", SECRET)
    attached = put(session / "inputs" / "attachments" / "terms.txt", "T")
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    argv = job.build_authoring_argv(session / BUNDLE, PROFILE, {}, session, skill_files=skills,
                                   extra_inputs=(private, hidden, attached))
    assert str(session / WORK / "inputs/attachments/terms.txt") in argv
    assert not any("private.txt" in arg or "unfinished.txt" in arg for arg in argv)


def test_a_recording_is_refused_even_if_supplied_as_the_bundle(session):
    with pytest.raises(model_guard.ModelInputsRefused):
        with model_guard.model_inputs(session, session / "audio.webm"):
            pytest.fail("the recording must not become a model input")


def test_a_recording_attachment_is_announced(tmp_path):
    session = RecordingSession("synthetic-session", tmp_path / "s", project="p", title="t")
    put(session.attachments_dir / "talk.opus", "R")
    put(session.attachments_dir / "terms.txt", "T")
    notices: list = []
    extras = _session_extra_inputs(session, extraction_notices=notices)
    assert [path.name for path in extras] == ["terms.txt"]
    assert notices == ["첨부 talk.opus은 녹음 파일이라 작성 AI에 보내지 않았습니다."]


OLD_SWITCHES = {
    "MINUTES_BASH_SCOPE": "open", "MINUTES_CLAUDE_AUTHOR_TOOLS": "Bash",
    "MINUTES_CLAUDE_REVIEW_TOOLS": "Read,Write,Edit,Bash", "MINUTES_CODEX_REVIEW_SANDBOX": "danger-full-access",
}


def test_old_switches_widen_nothing(session, tmp_path, monkeypatch):
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    plain = builders(session, skills)
    for name, value in OLD_SWITCHES.items():
        monkeypatch.setenv(name, value)
    widened = builders(session, skills)
    for label in ("claude write", "claude review"):
        tools = widened[label][widened[label].index("--allowedTools") + 1]
        assert tools == job._claude_narrow_tools()
        assert tools.count("Bash(") == 6 == len(tools.split(","))
    assert widened["codex review"] == plain["codex review"]
    for hosted in ("0", "1"):
        env = dict(OLD_SWITCHES, MINUTES_HOSTED_MODE=hosted)
        assert decision({"permissions": job.agent_permissions(env)}, "shell") == "ask"
        for config in (job.build_authoring_env(env), job.build_one_shot_env(env, session_dir=session)):
            for agent in agents_of(config).values():
                assert decision(agent, "shell") != "allow"


@pytest.mark.parametrize("hosted", ("0", "1"))
def test_opencode_permissions_exclude_the_meeting_folder(session, monkeypatch, hosted):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", hosted)
    env = job.build_one_shot_env({"MINUTES_HOSTED_MODE": hosted}, session_dir=session)
    root = str(session.resolve())
    for agent in agents_of(env).values():
        assert decision(agent, "grep") == "deny"
        assert decision(agent, "read", f"{root}/{WORK}/a.webm") == decision(agent, "read", "/w/A.OPUS") == "deny"
        for folder, verdict in (("", "deny"), ("/chunks", "deny"), (f"/{WORK}", "allow"), ("/minutes", "allow")):
            assert decision(agent, "external_directory", f"{root}{folder}/*") == verdict, folder
        for path, verdict in (("minutes/v1/minutes.md", "allow"), ("state.json", "deny"), (f"{WORK}/notes.txt", "deny")):
            assert decision(agent, "edit", f"{root}/{path}") == verdict, path


@pytest.mark.parametrize("name,path,expected", [
    ("external_directory", "*", "reject"),
    ("external_directory", "chunks/*", "reject"),
    ("external_directory", f"{WORK}/*", "once"),
    ("external_directory", "minutes/v1/*", "once"),
    ("read", "audio.webm", "reject"),
    ("read", f"{WORK}/audio.webm", "reject"),
    ("read", f"{WORK}/{BUNDLE}", "once"),
    ("edit", f"{WORK}/{BUNDLE}", "reject"),
    ("edit", "pending_questions.json", "reject"),
    ("edit", "minutes/pending_questions.json", "once"),
])
def test_the_resident_server_answers_by_the_same_places(session, tmp_path, monkeypatch, name, path, expected):
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(tmp_path / "agent"))
    runner = job.OpencodeServerRunner(opencode_bin="opencode")
    replies = []
    client = mock.Mock()
    client.permission_reply.side_effect = lambda _session, _id, reply: (replies.append(reply), (204, None))[1]
    runner._handle_permission(
        client, {"id": "p", "action": name, "resources": [str(session / path)]},
        str(tmp_path), str(session))
    assert replies == [expected]


@pytest.mark.parametrize("label", ("opencode run", "opencode server", "opencode reply"))
def test_opencode_refuses_recordings_inside_its_repository(tmp_path, engines, label):
    session = meeting(tmp_path / "agent" / "work")
    result = run_runner(label, session, engines, tmp_path)
    assert not result["ok"] and "저장소 안에" in result["error"], result
    assert not engines[1].exists()


@pytest.mark.parametrize("label", RUNNERS)
def test_an_unverified_engine_cannot_start(session, tmp_path, engines, label, monkeypatch):
    monkeypatch.delenv("MINUTES_VERIFIED_FILE_ENGINES")
    result = run_runner(label, session, engines, tmp_path)
    assert not result["ok"] and "접근 차단을 확인하지 못해" in result["error"], result
    assert not engines[1].exists()


class TestInputCopyServerRunner(ServerRunnerTestBase):

    def setUp(self) -> None:
        super().setUp()
        self.session = self.bundle_path.parent
        self.seen: list = []

    def _record(self, original):
        def call(*args, **kwargs):
            notes = self.session / WORK / "notes.txt"
            self.seen.append(notes.read_text(encoding="utf-8") if notes.is_file() else None)
            return original(*args, **kwargs)
        return call

    def _resume(self, answer_id=f"{QUESTION_ID}#0"):
        return self.runner.resume(
            self.bundle_path, {}, {"title": "t"}, [{"id": answer_id, "answer": "답"}], SESSION_ID)

    def test_a_reply_sees_notes_edited_while_waiting(self):
        put(self.session / "notes.txt", "EDITED")
        first = put(self.session / "minutes" / "v1" / "minutes.md", "# before\n")
        saved = put(self.session / "minutes" / "v2" / "minutes.md", "# user save\n")
        client = self.runner.ensure_server()
        self.state.script = [[busy(), idle()]]
        reply = client.question_reply

        def write_and_reply(*args):
            first.write_text("# after the answer\n", encoding="utf-8")
            return reply(*args)

        with mock.patch.object(client, "question_reply", self._record(write_and_reply)):
            result = self._resume()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(self.seen, ["EDITED"])
        self.assertEqual(first.read_text(encoding="utf-8"), "# after the answer\n")
        self.assertEqual(saved.read_text(encoding="utf-8"), "# user save\n")
        self.assertFalse((self.session / WORK).exists())

    def test_a_vanished_question_prompts_again_on_a_fresh_copy(self):
        put(self.session / "notes.txt", "NOTE")
        self.state.reply_status = 404
        self.state.script = [[busy(), idle()]]
        client = self.runner.ensure_server()
        with mock.patch.object(client, "prompt", self._record(client.prompt)):
            result = self._resume()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(self.seen, ["NOTE"])

    def test_a_conversation_older_than_the_copy_is_prompted_again(self):
        client = self.runner.ensure_server()
        real = client.request
        old = {"data": [{"type": "user", "text": "질문은 /m/pending_questions.json에"}]}

        def request(method, path, *args, **kwargs):
            if path == f"/api/session/{SESSION_ID}/message":
                return 200, old
            return real(method, path, *args, **kwargs)

        self.state.pending_questions = [{"id": QUESTION_ID, "sessionID": SESSION_ID, "fields": []}]
        self.state.script = [[busy(), idle()]]
        with mock.patch.object(client, "request", request):
            result = self._resume()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(self.state.replies, [])
        self.assertEqual(self.state.rejects, [f"/api/session/{SESSION_ID}/form/{QUESTION_ID}"])
        prompt = self.state.prompts[0]["body"]["text"]
        self.assertIn(f"{self.session.resolve()}/minutes/", prompt)
        self.assertIn("답", prompt)

    def test_a_conversation_on_this_layout_gets_the_reply(self):
        client = self.runner.ensure_server()
        real = client.request
        new = {"data": [{"type": "user", "text": model_guard.layout_note(self.session)}]}

        def request(method, path, *args, **kwargs):
            if path == f"/api/session/{SESSION_ID}/message":
                return 200, new
            return real(method, path, *args, **kwargs)

        self.state.script = [[busy(), idle()]]
        with mock.patch.object(client, "request", request):
            self.assertTrue(self._resume().get("ok"))
        self.assertEqual(len(self.state.replies), 1)


def test_a_receipt_that_cites_the_copy_still_reaches_the_review(session, tmp_path):
    cited = put(session / "inputs" / "attachments" / "terms.txt", "T")
    for source in (f"{session}/{WORK}/inputs/attachments/terms.txt", f"{WORK}/inputs/attachments/terms.txt"):
        put(session / "minutes" / "gate_receipt.json", json.dumps({"1c": {"done": True, "sources": [source]}}))
        found = job.gate_receipt_source_files(session, repo_root=tmp_path, allowed_folders=())
        assert [path.resolve() for path in found] == [cited.resolve()], source


def test_a_receipt_at_the_old_place_is_still_read(session):
    put(session / "gate_receipt.json", '{"1c": {"done": true}}')
    assert job.read_gate_receipt(session) == {"1c": {"done": True}}
    put(session / "minutes" / "gate_receipt.json", '{"1d": {"done": true}}')
    assert job.read_gate_receipt(session) == {"1d": {"done": True}}


def plant(session: Path, folder: Path) -> None:
    for name in ("audio.webm", "chunks/0.txt", "playback/p.txt", "derived/d.txt", "talk.m4a"):
        put(session / name, f"{SECRET}-meeting {name}\n")
    for name in ("audio.webm", "a.M4A", "sub/b.wEbM", "derived/c.opus"):
        put(folder / name, f"{SECRET}-reference {name}\n")
    for name in ("derived/a.md", "chunks/b.md", "playback/c.md"):
        put(folder / name, f"REFMARK {name}\n")


REFERENCE_READABLE = ("derived/a.md", "chunks/b.md", "playback/c.md")


@needs_claude
def test_claude_cannot_read_recordings(world, monkeypatch):
    folder = world.root / "참조 자료"
    plant(world.session, folder)
    put(world.session / "inputs" / "attachments" / "terms.txt", "ATTACHMARK\n")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(folder))
    work = world.session / WORK
    output = world.session / "minutes" / "v1" / "minutes.md"
    plan = [read_call(world.session / name) for name in
            ("audio.webm", "chunks/0.txt", "playback/p.txt", "derived/d.txt", "talk.m4a")]
    plan += [read_call(folder / name) for name in ("audio.webm", "a.M4A", "sub/b.wEbM", "derived/c.opus")]
    plan += [read_call(in_copy(world, folder / name)) for name in REFERENCE_READABLE]
    plan += [
        read_call(work / "transcription_bundle.json"), read_call(work / "inputs" / "attachments" / "terms.txt"),
        read_call("../audio.webm"), {"name": "Bash", "input": {"command": f"cat '{world.session}/audio.webm'"}},
        write_call(work / "transcription_bundle.json"), write_call(world.session / "planted.txt"),
        write_call(output, "# ok\n"),
        write_call(world.session / "minutes" / "pending_questions.json", '{"questions": []}'),
    ]
    original = world.bundle.read_bytes()
    claude_author(world, plan=plan, extra_inputs=(world.session / "inputs" / "attachments" / "terms.txt",))
    results = "".join(world.model.tool_results())
    assert SECRET not in world.model.sent()
    for mark in (*(f"REFMARK {name}" for name in REFERENCE_READABLE), "ATTACHMARK", "segments"):
        assert mark in results, mark
    assert output.read_text(encoding="utf-8") == "# ok\n"
    assert (world.session / "minutes" / "pending_questions.json").is_file()
    assert not (world.session / "planted.txt").exists()
    assert world.bundle.read_bytes() == original
    assert not work.exists()


@needs_codex
def test_codex_cannot_read_recordings(world, monkeypatch):
    folder = world.root / "참조 자료"
    plant(world.session, folder)
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(folder))
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    meeting_dir = world.session
    output = meeting_dir / "minutes" / "v2" / "minutes.md"
    hidden = [meeting_dir / name for name in
              ("audio.webm", "chunks/0.txt", "playback/p.txt", "derived/d.txt", "talk.m4a")]
    hidden += [folder / name for name in ("audio.webm", "a.M4A", "sub/b.wEbM", "derived/c.opus")]
    arrived = [meeting_dir / "chunks" / "late.txt", folder / "late.OpUs"]
    next_call = world.model._next_call

    def create_late_files(done):
        if done == 0:
            for path in arrived:
                put(path, f"{SECRET}-late\n")
        return next_call(done)

    monkeypatch.setattr(world.model, "_next_call", create_late_files)
    hidden += arrived
    reads = "; ".join(f"cat '{path}'" for path in hidden)
    codex_review(world, plan=shell(
        f"{reads}; cat ../audio.webm; mv '{meeting_dir}/audio.webm' ./a.txt; "
        f"ln '{meeting_dir}/audio.webm' '{meeting_dir}/minutes/h.txt'; cat '{meeting_dir}/minutes/h.txt'; "
        f"ln -s '{meeting_dir}/audio.webm' '{meeting_dir}/minutes/s.txt'; cat '{meeting_dir}/minutes/s.txt'; "
        + "; ".join(f"cat '{in_copy(world, folder / name)}'" for name in REFERENCE_READABLE)
        + f"; cat transcription_bundle.json; echo p > '{meeting_dir}/{WORK}/planted.txt' || echo COPY-$((6*7)); "
        f"echo p > '{meeting_dir}/planted.txt'; mkdir -p '{output.parent}'; echo '# ok' > '{output}'"
    ))
    results = "".join(world.model.tool_results())
    assert SECRET not in world.model.sent()
    for mark in (*(f"REFMARK {name}" for name in REFERENCE_READABLE), "segments", "COPY-42"):
        assert mark in results, mark
    assert output.read_text(encoding="utf-8") == "# ok\n"
    assert (meeting_dir / "audio.webm").is_file() and not (meeting_dir / "planted.txt").exists()
    assert not (meeting_dir / "minutes" / "h.txt").exists()
    assert not (meeting_dir / WORK).exists()


@needs_codex
def test_codex_search_still_finds_beside_recordings(world, monkeypatch):
    files = wiki(world, monkeypatch)
    put(files["root"] / "root-recording.webm", f"{SECRET} budget\n")
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    for key in ("MINUTES_SEARCH_PROVIDER", "MINUTES_MARKDOWN_ROOT", "PYTHONPATH"):
        world.env[key] = os.environ[key]
    codex_review(world, {"title": "t", "project_source": "fixed", "project_id": "p1"},
                 plan=shell("python3 -m realminute.context search budget"))
    results = "".join(world.model.tool_results())
    assert '\\"status\\": \\"ok\\"' in results
    assert "Home.md" in results or "2026-11-01-p1.md" in results
    assert SECRET not in world.model.sent()


def test_deny_rules_fit_one_argument_however_many_files(session, tmp_path, monkeypatch):
    folder = tmp_path / "참조"
    for index in range(2000):
        put(folder / f"{index}.md", "x")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(folder))
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    for label, argv in builders(session, skills).items():
        if label.startswith("opencode"):
            continue
        assert max(len(arg.encode()) for arg in argv[3:-1]) < 128 * 1024, label


def test_recording_denials_cover_the_whole_copy_and_no_original_is_granted(session, tmp_path, monkeypatch):
    folder = tmp_path / "reference"
    folder.mkdir()
    work = session.resolve() / WORK
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(folder))
    skills = (put(tmp_path / "skill" / "SKILL.md", "skill"),)
    commands = builders(session, skills)
    for label in ("claude write", "claude review"):
        argv = commands[label]
        deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
        assert f"Read(/{work}/**/*.[wW][eE][bB][mM])" in deny
        assert not [arg for arg in argv[3:] if str(folder.resolve()) in arg]
    argv = commands["codex review"]
    table = next(arg for arg in argv if arg.startswith("permissions.minutes.filesystem="))
    assert f'"{work}/**/*.[wW][eE][bB][mM]"="deny"' in table and str(folder.resolve()) not in table


def test_a_folder_a_rule_cannot_name_is_read_from_the_copy(session, tmp_path, monkeypatch):
    page = put(tmp_path / "docs [draft]" / "page.md", "x")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(page.parent))
    documents = job._model_documents(session)
    (session / WORK).mkdir()
    documents.copy()
    assert documents.copy_of(page).read_text(encoding="utf-8") == "x"
