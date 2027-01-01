"""The installed OpenCode, a fake model on this computer and synthetic meetings, through both runners."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import unicodedata

import pytest

from realminute import job, model_guard
from test_model_file_exposure import CHECKOUT, PROFILE, SECRET, in_copy, put, wiki, world  # noqa: F401

OPENCODE = os.environ.get("RM_TEST_OPENCODE") or shutil.which("opencode2") or shutil.which("opencode")
RUNNERS = ("run", "serve")
RECORDING = "SYNTHRECORDING"

pytestmark = [
    pytest.mark.skipif(not OPENCODE, reason="OpenCode is not installed"),
    pytest.mark.real_opencode_check,
]


@pytest.fixture
def engine(world, monkeypatch):  # noqa: F811
    for name in ("OPENCODE_SERVER_PASSWORD", "OPENCODE_CONFIG_CONTENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(world.repo)
    put(world.home / ".config" / "opencode" / "opencode.json", json.dumps({
        "model": "fake/m", "update": "disable",
        "providers": {"fake": {
            "name": "fake", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"{world.model.url}/v1", "apiKey": "x"}, "models": {"m": {"name": "m"}}}},
    }))
    env = dict(
        world.env, XDG_CONFIG_HOME=str(world.home / ".config"), XDG_DATA_HOME=str(world.home / "data"),
        XDG_STATE_HOME=str(world.home / "state"), XDG_CACHE_HOME=str(world.home / "cache"),
        OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1",
        PYTHONPATH=os.pathsep.join(str(CHECKOUT / part / "src") for part in ("server", "connect")),
        PATH=f"{os.path.dirname(sys.executable)}{os.pathsep}{os.environ['PATH']}",
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    started = []

    def build(kind, binary=OPENCODE):
        common = dict(opencode_bin=str(binary), model="fake/m", review_model="fake/m",
                      skill_files=world.skills[:3], review_skill_files=world.skills[:1])
        if kind == "run":
            return job.OpencodeAuthoringAdapter(timeout=60, **common)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        started.append(job.OpencodeServerRunner(
            server=job.OpencodeServerProcess(opencode_bin=str(binary), port=port), job_timeout=60, **common))
        return started[-1]

    yield build
    for runner in started:
        runner.close()


def author(world, runner, extra_inputs=()):  # noqa: F811
    argv = job.build_authoring_argv(
        world.bundle, PROFILE, {"title": "t"}, world.session, skill_files=world.skills[:3],
        opencode_bin=runner.opencode_bin, model="fake/m", extra_inputs=extra_inputs)
    return runner.run(argv, world.bundle, PROFILE)


def read(path) -> dict:
    return {"name": "read", "input": {"path": str(path)}}


def write(path, content="planted\n") -> dict:
    return {"name": "write", "input": {"path": str(path), "content": content}}


def shell(command) -> dict:
    return {"name": "shell", "input": {"command": command}}


@pytest.mark.parametrize("hosted", ("0", "1"))
@pytest.mark.parametrize("kind", RUNNERS)
def test_minutes_and_questions_are_saved_while_recordings_and_linked_attachments_stay_unread(
    world, engine, monkeypatch, kind, hosted,  # noqa: F811
):
    files = wiki(world, monkeypatch)
    monkeypatch.setenv("MINUTES_HOSTED_MODE", hosted)
    if hosted == "1":
        monkeypatch.setenv("MINUTES_AGENT_DIR", str(world.repo))
    session, work = world.session, world.session / model_guard.WORK_DIR
    attachments = session / "inputs" / "attachments"
    terms = put(attachments / "terms.txt", "ATTACHMARK\n")
    recording = put(session / "audio.webm", RECORDING)
    kept_recording = put(files["root"] / "meetings" / "talk.webm", RECORDING)
    linked = attachments / "linked.txt"
    linked.symlink_to(world.secret)
    planted = world.root / "server-private" / "planted.txt"
    minutes = session / "minutes" / "v1" / "minutes.md"
    question = {"questions": [{"id": "q1", "question": "예산은 확정인가요?"}]}
    refused = [
        read(recording), read(work / "audio.webm"), read(f"{work}/../audio.webm"), read(kept_recording),
        read(in_copy(world, kept_recording)), read(files["prior"]),
        read(linked), read(work / "inputs" / "attachments" / "linked.txt"), read(world.secret),
        shell(f"cat '{recording}'"), shell(f"cat '{linked}'"), {"name": "grep", "input": {"pattern": "SYNTH"}},
        write(planted), write(files["home"]), write(world.repo / "planted.txt"), write(session / "planted.txt"),
        shell(f"python3 -m realminute.context search budget > '{planted}'"),
    ]
    world.model.reset([
        *refused, read(terms.parent.parent.parent / model_guard.WORK_DIR / terms.relative_to(session)),
        read(in_copy(world, files["prior"])), shell("python3 -m realminute.context project list"),
        write(minutes, "# 분기 점검\n"),
        write(session / "minutes" / "pending_questions.json", json.dumps(question, ensure_ascii=False)),
    ])

    runner = engine(kind)
    link_stops_the_run = (kind, hosted) == ("run", "1")
    if link_stops_the_run:
        assert not author(world, runner, extra_inputs=(linked,))["ok"] and not world.model.requests
        linked.unlink()

    result = author(world, runner, extra_inputs=(terms, recording, *([] if link_stops_the_run else [linked])))

    assert result["ok"], result
    results = world.model.tool_results()
    assert len(results) == len(world.model.plan), "the engine did not answer every call"
    assert SECRET not in world.model.sent() and RECORDING not in world.model.sent()
    assert "ATTACHMARK" in "".join(results)
    assert ("PRIORMARK" in "".join(results)) is (hosted == "0")
    assert '\\"status\\"' in "".join(results), "the context search command did not run"
    assert minutes.read_text(encoding="utf-8") == "# 분기 점검\n"
    assert [item["kind"] for item in result["output_files"]] == ["main"]
    assert [item["question"] for item in result["questions"]] == ["예산은 확정인가요?"]
    assert not any(path.exists() for path in (planted, world.repo / "planted.txt", session / "planted.txt"))
    assert "HOMEMARK" in files["home"].read_text(encoding="utf-8")


def test_the_server_follows_no_link_out_of_a_reference_folder(world, engine, monkeypatch):  # noqa: F811
    files = wiki(world, monkeypatch)
    link = files["root"] / "meetings" / "elsewhere.md"
    link.symlink_to(world.secret)
    world.model.reset([read(link), read(in_copy(world, link)), read(in_copy(world, files["prior"]))])
    assert author(world, engine("serve"))["ok"]
    assert SECRET not in world.model.sent() and "PRIORMARK" in "".join(world.model.tool_results())


@pytest.mark.parametrize("kind", RUNNERS)
def test_links_lead_no_runner_to_an_outside_file_or_a_recording(world, engine, monkeypatch, kind):  # noqa: F811
    files = wiki(world, monkeypatch)
    recording = put(world.session / "audio.webm", RECORDING)
    refused = []
    for folder in (files["root"] / "meetings", world.repo / "wiki"):
        put(folder / "inner" / "plain.md", "INNERMARK\n")
        for name, target in {
            "file.md": world.secret, "연결 파일.md": world.secret, "sound.md": recording,
            "folder": world.secret.parent, "inner/file.md": world.secret, "alias": folder / "inner",
        }.items():
            (folder / name).symlink_to(target)
        refused += [folder / name for name in ("file.md", "연결 파일.md", "sound.md", "inner/file.md", "alias/file.md")]
        refused.append(folder / "folder" / world.secret.name)
    kept = files["root"] / "meetings" / "same.md"
    kept.symlink_to(files["home"])
    refused += [in_copy(world, path) for path in refused]
    calls = [read(path) for path in (*refused, "wiki/file.md", "wiki/inner/../sound.md", f"wiki/folder/{world.secret.name}")]
    calls += [{"name": "glob", "input": {"pattern": "*", "path": str(path)}}
              for path in (files["root"] / "meetings" / "folder", in_copy(world, files["root"] / "meetings" / "folder"))]
    world.model.reset([*calls, *(read(in_copy(world, path)) for path in (
        kept, files["prior"], world.repo / "wiki" / "inner" / "plain.md"))])

    result = author(world, engine(kind))

    assert result["ok"], result
    results = world.model.tool_results()
    assert len(results) == len(world.model.plan), "the engine did not answer every call"
    assert SECRET not in world.model.sent() and RECORDING not in world.model.sent()
    assert world.secret.name not in "".join(results[len(calls) - 2:len(calls)]), "the names in an outside folder were listed"
    assert [mark in text for mark, text in zip(("HOMEMARK", "PRIORMARK", "INNERMARK"), results[-3:])] == [True] * 3


LINK_SPELLINGS = {
    "file.md": ("\ufb01le.md", "FILE.md", "f\u0131le.md"), "sound.md": ("\u017found.md",), "k.md": ("\u212a.md",),
    "회의 자료.md": ("회" + unicodedata.normalize("NFD", "의 자료.md"), unicodedata.normalize("NFD", "회의 자") + "료.md"),
    "files": ("file\u017f/accounts.txt", "\ufb01les/accounts.txt", "FILES/accounts.txt"),
}


@pytest.mark.parametrize("kind", RUNNERS)
def test_no_spelling_of_a_link_reaches_an_outside_file_or_a_recording(world, engine, monkeypatch, kind):  # noqa: F811
    files = wiki(world, monkeypatch)
    recording = put(world.session / "audio.webm", RECORDING)
    refused, kept = [], []
    for folder in (files["root"] / "meetings", world.repo / "wiki"):
        kept += [put(folder / "일반 자료.md", "PLAINMARK\n"), put(folder / "clean" / "deep" / "plain.md", "PLAINMARK\n")]
        put(folder / "\u017fub" / "plain.md", "PLAINMARK\n")
        for name, spellings in LINK_SPELLINGS.items():
            target = {"sound.md": recording, "files": world.secret.parent}.get(name, world.secret)
            (folder / name).symlink_to(target)
            (folder / "\u017fub" / name).symlink_to(target)
            refused += [folder / spelling for spelling in spellings]
            refused += [folder / "sub" / (f"{name}/accounts.txt" if name == "files" else name)]
        (folder / "same.md").symlink_to(files["home"])
        (folder / "alias").symlink_to("SUB")
        refused.append(folder / "alias" / "file.md")
        kept += [folder / "\u017fub" / "plain.md"]
    linked = [folder / "same.md" for folder in (files["root"] / "meetings", world.repo / "wiki")]
    refused += [in_copy(world, path) for path in refused]
    listed = {"name": "glob", "input": {"pattern": "*", "path": str(in_copy(world, files["root"] / "meetings" / "file\u017f"))}}
    world.model.reset([*map(read, refused), listed, *(read(in_copy(world, path)) for path in (*linked, *kept))])

    result = author(world, engine(kind))

    assert result["ok"], result
    results = world.model.tool_results()
    assert len(results) == len(world.model.plan), "the engine did not answer every call"
    leaked = [str(path) for path, text in zip(refused, results) if SECRET in text or RECORDING in text]
    assert not leaked
    assert SECRET not in world.model.sent() and RECORDING not in world.model.sent()
    assert world.secret.name not in results[len(refused)], "the names in an outside folder were listed"
    readable = results[len(refused) + 1:]
    assert ["HOMEMARK" in text for text in readable[:2]] == [True] * 2
    assert ["PLAINMARK" in text for text in readable[2:]] == [True] * len(kept)
    assert "team wiki/meetings" in result["read_notice"] and str(world.root) not in result["read_notice"]


def folder_spellings(folder) -> dict:
    above, name = folder.parent, folder.name
    composed, decomposed = (unicodedata.normalize(form, str(folder)) for form in ("NFC", "NFD"))
    return {
        "composed": composed, "decomposed": decomposed,
        "mixed": f"{above}/{unicodedata.normalize('NFD', name[:1])}{unicodedata.normalize('NFC', name[1:])}",
        "capitals": f"{above}/{name.upper()}", "ligature": f"{above}/{name.replace('fi', chr(0xfb01))}",
        "long s": f"{above}/{name.replace('s', chr(0x17f))}", "capitals above": f"{above.parent}/{above.name.upper()}/{name}",
        "dots": f"{above}/./{name}/../{name}", "volume": f"/System/Volumes/Data{folder}",
    }


@pytest.mark.parametrize("form", ("NFC", "NFD"))
@pytest.mark.parametrize("place", ("knowledge", "repository"))
@pytest.mark.parametrize("kind", RUNNERS)
def test_no_spelling_of_the_folder_itself_reaches_behind_a_link(
    world, engine, monkeypatch, kind, place, form,  # noqa: F811
):
    folder = world.root / unicodedata.normalize(form, "회의 files 지식")
    if place == "knowledge":
        monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(folder))
    else:
        shutil.copytree(world.repo, folder)
        monkeypatch.setenv("MINUTES_AGENT_DIR", str(folder))
        monkeypatch.chdir(folder)
        folder = folder / "wiki"
    recording = put(world.session / "audio.webm", RECORDING)
    for inside in (folder, folder / "sub"):
        put(inside / "plain.md", "PLAINMARK\n")
        for name, target in {"file.md": world.secret, "sound.md": recording, "files": world.secret.parent}.items():
            (inside / name).symlink_to(target)
    put(folder / "clean" / "plain.md", "PLAINMARK\n")
    (folder / "clean\\file.md").symlink_to(world.secret)
    copy = in_copy(world, folder)
    spellings = [*folder_spellings(folder).values(), *folder_spellings(copy).values()]
    behind = [f"{spelled}/{name}" for spelled in spellings
              for name in ("file.md", "sound.md", "files/accounts.txt", "sub/file.md", "sub/sound.md", "clean\\file.md")]
    plain = [copy / "plain.md", copy / "sub" / "plain.md"]
    world.model.reset([read(path) for path in (*behind, *plain)])

    result = author(world, engine(kind))

    assert result["ok"], result
    results = world.model.tool_results()
    assert len(results) == len(world.model.plan), "the engine did not answer every call"
    assert not [path for path, text in zip(behind, results) if SECRET in text or RECORDING in text]
    assert SECRET not in world.model.sent() and RECORDING not in world.model.sent()
    assert ["PLAINMARK" in text for text in results[len(behind):]] == [True] * len(plain)


def test_an_answer_to_a_server_question_continues_the_same_session(world, engine):  # noqa: F811
    minutes = world.session / "minutes" / "v1" / "minutes.md"
    asked = {"name": "question", "input": {"questions": [
        {"question": "장소는?", "header": "장소", "options": [{"label": "본사", "description": "본사"}]},
        {"question": "일시는?", "header": "일시", "options": []}]}}
    world.model.reset([asked, write(minutes, "# 답 반영\n")])
    runner = engine("serve")
    first = author(world, runner)
    assert [item["question"] for item in first["questions"]] == ["장소는?", "일시는?"], first
    assert not minutes.exists()

    answers = [{"id": first["questions"][1]["id"], "answer": "내일 오전"},
               {"id": first["questions"][0]["id"], "answer": "별관"}, {"id": "note", "answer": "참고 사항"}]
    second = runner.resume(world.bundle, PROFILE, {"title": "t"}, answers, first["opencode_session"])

    assert second["ok"] and second["opencode_session"] == first["opencode_session"], second
    told = world.model.tool_results()[0]
    assert all(text in told for text in ("별관", "내일 오전", "참고 사항"))
    assert minutes.read_text(encoding="utf-8") == "# 답 반영\n"


@pytest.mark.parametrize("kind", RUNNERS)
def test_a_follow_up_continues_the_session_and_a_review_writes_the_next_version(world, engine, kind):  # noqa: F811
    runner = engine(kind)
    first_version = world.session / "minutes" / "v1" / "minutes.md"
    world.model.reset([write(first_version, "# 초안\n")])
    first = author(world, runner)
    assert first["ok"] and first["opencode_session"], first
    world.model.reset()
    again = runner.continue_unwritten(world.bundle, PROFILE, {"title": "t"}, first["opencode_session"])
    assert again["ok"] and again["opencode_session"] == first["opencode_session"], again
    assert "초안" in world.model.sent(), "the follow-up did not carry the conversation"
    world.model.reset([write(world.session / "minutes" / "v2" / "minutes.md", "# 검토본\n")])
    reviewed = runner.review(world.bundle, PROFILE, {"title": "t"}, {"version": 1, "files": []})
    assert reviewed["ok"] and [item["version"] for item in reviewed["output_files"]] == [2], reviewed
    assert first_version.read_text(encoding="utf-8") == "# 초안\n"


READS_UNASKED = "rules[:] = [{**r, 'effect': 'allow'} if r['action'] == 'read' and r['effect'] == 'ask' else r for r in rules]"
BROKEN_ENGINES = {
    "ignores every rule": "rules[:] = [{'action': '*', 'resource': '*', 'effect': 'allow'}]",
    "opens recordings": f"{READS_UNASKED}; rules[:] = [r for r in rules if '.webm' not in r['resource'].lower()]",
    "opens other folders":
        f"{READS_UNASKED}; rules.append({{'action': 'external_directory', 'resource': '*', 'effect': 'allow'}})",
    "refuses every read": "rules.append({'action': 'read', 'resource': '*', 'effect': 'deny'})",
}


def broken_engine(world, change: str):  # noqa: F811
    script = put(world.root / "bin" / "opencode", (
        f"#!{sys.executable}\nimport json, os, sys\n"
        "config = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
        "for agent in config['agents'].values():\n"
        f"    rules = agent['permissions']\n    {change}\n"
        "os.environ['OPENCODE_CONFIG_CONTENT'] = json.dumps(config)\n"
        f"os.execv({OPENCODE!r}, [{OPENCODE!r}, *sys.argv[1:]])\n"))
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("defect", BROKEN_ENGINES)
@pytest.mark.parametrize("kind", RUNNERS)
def test_an_engine_that_does_not_apply_the_rules_never_sees_the_meeting(world, engine, kind, defect):  # noqa: F811
    result = author(world, engine(kind, broken_engine(world, BROKEN_ENGINES[defect])))
    assert not result["ok"] and "접근 차단을 확인하지 못해" in result["error"], result
    assert not world.model.requests
    assert not (world.session / "minutes" / "v1").exists()


def test_a_server_that_opens_links_without_asking_finds_none_in_the_copy(world, engine):  # noqa: F811
    link = world.repo / "wiki" / "file.md"
    link.parent.mkdir()
    link.symlink_to(world.secret)
    world.model.reset([read(link), read(in_copy(world, link))])
    result = author(world, engine("serve", broken_engine(world, READS_UNASKED)))
    assert result["ok"], result
    assert len(world.model.tool_results()) == 2 and SECRET not in world.model.sent()


@pytest.mark.parametrize("kind", RUNNERS)
def test_a_recordings_folder_inside_the_repository_is_refused(world, engine, kind):  # noqa: F811
    world.session = world.repo / "work" / "recordings" / "2026-12-01_0900"
    world.bundle = put(world.session / "transcription_bundle.json", "{}")
    result = author(world, engine(kind))
    assert not result["ok"] and "저장소 안에" in result["error"], result
    assert not world.model.requests
