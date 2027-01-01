import itertools
import json
import os
import shlex
import shutil
import unicodedata
from pathlib import Path

import pytest

from opencode_rules import agents as _agents, decision
from realminute import context, job, model_guard


def _reach(agent: dict, target: Path | str, action: str = "external_directory", *, resolve: bool = True) -> str:
    return decision(agent, action, Path(target).resolve() if resolve else target)


@pytest.mark.parametrize("hosted", [False, True])
def test_one_shot_run_allows_only_the_read_commands(monkeypatch, hosted):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1" if hosted else "0")
    env = job.build_one_shot_env({"MINUTES_SEARCH_CLI": "synthetic-context"})

    for agent in _agents(env).values():
        assert decision(agent, "tool_added_later") == decision(agent, "subagent") == decision(agent, "grep") == "deny"
        assert decision(agent, "read") == decision(agent, "edit") == "allow"
        assert decision(agent, "read", "/m/a.webm") == "deny"
        for form in job.ONE_SHOT_CLI_FORMS:
            command = f"synthetic-context {form.replace('*', 'q')}"
            assert decision(agent, "shell", command) == "allow"
            assert all(decision(agent, "shell", f"{command} {mark}") == "deny" for mark in "<>$")
        for command in ("cat /etc/hosts", "synthetic-context glossary learn q", "synthetic-context", "ls"):
            assert decision(agent, "shell", command) == "deny"


def test_one_shot_forms_match_the_server_command_check(monkeypatch):
    monkeypatch.delenv("MINUTES_SEARCH_CLI", raising=False)
    samples = {
        "search *": 'search "q" --top 3',
        "project list": "project list",
        "project resolve *": 'project resolve "p"',
        "weekly-plan *": "weekly-plan 2026-01-02 --text",
        "glossary hints *": 'glossary hints "p"',
        "glossary terms *": 'glossary terms "p" --top 5',
    }
    assert set(samples) == set(job.ONE_SHOT_CLI_FORMS)
    for sample in samples.values():
        assert job._bash_command_allowed(f"{job.search_cli()} {sample}"), shlex.quote(sample)


def test_old_open_shell_scope_does_not_change_permissions(monkeypatch):
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    base = {"MINUTES_BASH_SCOPE": "open"}
    for agent in _agents(job.build_one_shot_env(base)).values():
        assert decision(agent, "shell") == "deny"
    for agent in _agents(job.build_authoring_env(base)).values():
        assert decision(agent, "shell") == "ask"


def test_authoring_run_hands_the_allow_list_to_opencode(monkeypatch, tmp_path):
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    agent = tmp_path / "agent"
    (agent / ".git").mkdir(parents=True)
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(agent))
    seen = tmp_path / "config.json"
    fake = tmp_path / "opencode"
    fake.write_text('#!/bin/sh\nprintf %s "$OPENCODE_CONFIG_CONTENT" > "$SEEN"\n', encoding="utf-8")
    fake.chmod(0o755)
    session = tmp_path / "session"
    session.mkdir()
    bundle = session / "bundle.md"
    bundle.write_text("synthetic", encoding="utf-8")
    runner = job.OpencodeAuthoringAdapter(opencode_bin=str(fake))
    argv = job.build_authoring_argv(bundle, {}, {}, session, opencode_bin=str(fake))

    result = runner.run(argv, bundle, {}, env={"PATH": "/usr/bin:/bin", "SEEN": str(seen), "MINUTES_MODEL_ENV_PASS": "SEEN"})

    assert result["ok"], result
    config = json.loads(seen.read_text(encoding="utf-8"))["agents"]
    assert decision(config[job.SKILL_AGENT_NAME], "shell") == "deny"


def _run_hosted_one_shot(monkeypatch, agent_dir: Path, session_dir: Path, tmp_path: Path):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(agent_dir))
    (agent_dir / ".git").mkdir()
    for path in job.hosted_skill_inputs(review=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic", encoding="utf-8")
    seen = tmp_path / "hosted-config.json"
    seen_argv = tmp_path / "hosted-argv.txt"
    fake = tmp_path / "opencode"
    fake.write_text(
        '#!/bin/sh\nprintf %s "$OPENCODE_CONFIG_CONTENT" > "$SEEN"\n'
        'printf "%s\\n" "$@" > "$SEEN_ARGV"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    bundle = session_dir / "bundle.md"
    bundle.write_text("synthetic", encoding="utf-8")
    runner = job.OpencodeAuthoringAdapter(opencode_bin=str(fake))
    argv = job.build_authoring_argv(bundle, {}, {}, session_dir, opencode_bin=str(fake))
    result = runner.run(
        argv, bundle, {},
        env={"PATH": "/usr/bin:/bin", "SEEN": str(seen), "SEEN_ARGV": str(seen_argv),
             "MINUTES_MODEL_ENV_PASS": "SEEN SEEN_ARGV"},
    )
    return result, seen, seen_argv


def test_hosted_one_shot_allows_only_its_own_session_dir(monkeypatch, tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    sessions = tmp_path / "sessions"
    session = sessions / "meeting-a"
    other = sessions / "meeting-b"
    prefix_sibling = sessions / "meeting-a-copy"
    (session / "minutes" / "v1").mkdir(parents=True)
    other.mkdir(parents=True)
    prefix_sibling.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("synthetic-secret", encoding="utf-8")
    other_file = other / "minutes.md"
    other_file.write_text("synthetic-other", encoding="utf-8")

    result, seen, _ = _run_hosted_one_shot(monkeypatch, agent_dir, session, tmp_path)
    assert result["ok"], result
    agents = json.loads(seen.read_text(encoding="utf-8"))["agents"]

    for name in (job.SKILL_AGENT_NAME, job.REVIEW_AGENT_NAME):
        rules = agents[name]
        assert decision(rules, "external_directory") == decision(rules, "edit") == "deny"
        assert _reach(rules, session) == "deny"
        assert _reach(rules, session / "bundle.md") == "deny"
        assert _reach(rules, session / ".model-work" / "bundle.md") == "allow"
        assert _reach(rules, session / "minutes" / "v1" / "minutes.md") == "allow"
        assert _reach(rules, session / "notes..draft.md") == "deny"
        assert _reach(rules, other_file) == "deny"
        assert _reach(rules, prefix_sibling / "minutes.md") == "deny"
        assert _reach(rules, secret) == "deny"
        assert _reach(rules, f"{session.resolve()}/../secret.txt", resolve=False) == "deny"
        assert _reach(rules, f"{session.resolve()}/..", resolve=False) == "deny"
        assert _reach(rules, session / "minutes" / "v1" / "minutes.md", "edit") == "allow"
        assert _reach(rules, agent_dir / "SKILL.md", "edit") == "deny"
        assert _reach(rules, other_file, "edit") == "deny"
        assert _reach(rules, secret, "edit") == "deny"
        assert _reach(rules, f"{session.resolve()}/../secret.txt", "edit", resolve=False) == "deny"


def test_hosted_one_shot_refuses_symlinks_inside_session_dir(monkeypatch, tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    sessions = tmp_path / "sessions"
    session = sessions / "meeting-a"
    other = sessions / "meeting-b"
    session.mkdir(parents=True)
    other.mkdir(parents=True)
    secret = other / "secret.txt"
    secret.write_text("synthetic-secret", encoding="utf-8")
    (session / "link-other").symlink_to(secret)

    result, seen, _ = _run_hosted_one_shot(monkeypatch, agent_dir, session, tmp_path)
    assert not result["ok"]
    assert "심볼릭 링크" in result["error"]
    assert not seen.exists()


def test_hosted_one_shot_refuses_symlink_session_dir(monkeypatch, tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    real_session = tmp_path / "real-meeting-a"
    real_session.mkdir()
    linked_session = tmp_path / "linked-meeting-a"
    linked_session.symlink_to(real_session)

    result, seen, _ = _run_hosted_one_shot(monkeypatch, agent_dir, linked_session, tmp_path)
    assert not result["ok"]
    assert "심볼릭 링크" in result["error"]
    assert not seen.exists()


def test_hosted_one_shot_refuses_hardlink_inside_session_dir(monkeypatch, tmp_path):
    import os

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    sessions = tmp_path / "sessions"
    session = sessions / "meeting-a"
    other = sessions / "meeting-b"
    session.mkdir(parents=True)
    other.mkdir(parents=True)
    secret = other / "secret.txt"
    secret.write_text("synthetic-secret", encoding="utf-8")
    os.link(secret, session / "hardlink-secret.txt")

    result, seen, _ = _run_hosted_one_shot(monkeypatch, agent_dir, session, tmp_path)
    assert not result["ok"]
    assert "하드 링크" in result["error"]
    assert not seen.exists()


def test_rewrite_session_paths_handles_postposition_and_period():
    raw = Path("/tmp/run/meeting-a")
    resolved = Path("/private/tmp/run/meeting-a")
    argv = [
        "opencode",
        "run",
        (
            "경로 /tmp/run/meeting-a에서 읽고 /tmp/run/meeting-a의 파일도 보며 "
            "/tmp/run/meeting-a. "
            "다른 폴더 /tmp/run/meeting-a-copy, /tmp/run/meeting-a2, "
            "/tmp/run/meeting-a_v2, /tmp/run/meeting-a.bak, "
            "/private/tmp/run/meeting-a 는 그대로."
        ),
        "-f",
        "/tmp/run/meeting-a/bundle.md",
    ]
    out = job._rewrite_session_paths(argv, raw, resolved)
    assert out[2] == (
        "경로 /private/tmp/run/meeting-a에서 읽고 /private/tmp/run/meeting-a의 파일도 보며 "
        "/private/tmp/run/meeting-a. "
        "다른 폴더 /tmp/run/meeting-a-copy, /tmp/run/meeting-a2, "
        "/tmp/run/meeting-a_v2, /tmp/run/meeting-a.bak, "
        "/private/tmp/run/meeting-a 는 그대로."
    )
    assert out[4] == "/private/tmp/run/meeting-a/bundle.md"


def test_session_directory_rules_cover_windows_backslashes(monkeypatch):
    class _FakeWinPath:
        def __init__(self, text):
            self._text = text
            self.parent = self if text == "C:\\" else _FakeWinPath("C:\\")

        def resolve(self):
            return self

        def __str__(self):
            return self._text

    monkeypatch.setattr(job, "Path", lambda value: value if isinstance(value, _FakeWinPath) else Path(value))
    folders = job._session_directory_rules(_FakeWinPath(r"C:\sessions\meeting-a"))
    assert folders is not None
    rules = {"permissions": job._rules("external_directory", folders)}
    assert _reach(rules, r"C:\sessions\meeting-a", resolve=False) == "allow"
    assert _reach(rules, r"C:\sessions\meeting-a\bundle.md", resolve=False) == "allow"
    assert _reach(rules, "C:/sessions/meeting-a/minutes/v1/minutes.md", resolve=False) == "allow"
    assert _reach(rules, r"C:\sessions\meeting-b\secret.txt", resolve=False) == "deny"
    assert _reach(rules, r"C:\sessions\meeting-a\..\secret.txt", resolve=False) == "deny"
    assert _reach(rules, r"C:\sessions\meeting-a\..", resolve=False) == "deny"
    assert _reach(rules, r"C:/sessions/meeting-a\..\secret.txt", resolve=False) == "deny"


def test_hosted_one_shot_rewrites_tmp_symlink_prefix_in_argv(monkeypatch, tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    real_root = tmp_path / "private-like"
    session = real_root / "meeting-a"
    other = real_root / "meeting-b"
    session.mkdir(parents=True)
    other.mkdir(parents=True)
    link_root = tmp_path / "tmp-like"
    link_root.symlink_to(real_root)

    result, seen, seen_argv = _run_hosted_one_shot(monkeypatch, agent_dir, link_root / "meeting-a", tmp_path)
    assert result["ok"], result
    agents = json.loads(seen.read_text(encoding="utf-8"))["agents"]
    rules = agents[job.SKILL_AGENT_NAME]
    argv_text = seen_argv.read_text(encoding="utf-8")
    assert str(link_root / "meeting-a") not in argv_text
    assert str(session.resolve()) in argv_text
    assert _reach(rules, session / "bundle.md") == "deny"
    assert _reach(rules, session / ".model-work" / "bundle.md") == "allow"
    assert _reach(rules, other / "secret.txt") == "deny"


def test_hosted_one_shot_without_real_tmp_prefix_stays_scoped(monkeypatch):
    if not Path("/tmp").is_symlink():
        pytest.skip("/tmp is not a symlink on this host")
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as raw_dir:
        root = Path(raw_dir)
        session = root / "meeting-a"
        other = root / "meeting-b"
        session.mkdir()
        other.mkdir()
        secret = other / "secret.txt"
        secret.write_text("synthetic", encoding="utf-8")

        env = job.build_one_shot_env({}, session_dir=session)
        rules = _agents(env)[job.SKILL_AGENT_NAME]
        assert _reach(rules, session / "bundle.md") == "deny"
        assert _reach(rules, session.resolve() / ".model-work" / "bundle.md") == "allow"
        assert _reach(rules, secret) == "deny"


def test_hosted_one_shot_refuses_unsafe_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    no_session = _agents(job.build_one_shot_env({}))
    assert decision(no_session[job.SKILL_AGENT_NAME], "external_directory") == "ask"
    root_env = _agents(job.build_one_shot_env({}, session_dir=Path("/")))
    assert decision(root_env[job.SKILL_AGENT_NAME], "external_directory", "/etc/*") == "deny"
    glob_dir = tmp_path / "meeting-[a]"
    glob_dir.mkdir()
    glob_env = _agents(job.build_one_shot_env({}, session_dir=glob_dir))
    assert decision(glob_env[job.SKILL_AGENT_NAME], "external_directory", f"{glob_dir}/minutes/*") == "deny"


def test_non_hosted_one_shot_fences_external_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    env = job.build_one_shot_env({}, session_dir=tmp_path / "meeting-a")
    rules = _agents(env)[job.SKILL_AGENT_NAME]
    session = (tmp_path / "meeting-a").resolve()
    assert decision(rules, "external_directory") == decision(rules, "external_directory", f"{session}/*") == "deny"
    for folder in (".model-work", "minutes"):
        assert decision(rules, "external_directory", f"{session / folder}/*") == "allow"


def _write(path: Path, text: str = "synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


SECRET = "behind-the-link"


@pytest.fixture
def places(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    for name in ("sessions/m/bundle.json", "repo/.git/HEAD", "repo/top.md", "wiki/top.md", "repo/wiki/top.md"):
        _write(root / name)
    for name in ("outside/secret.txt", "sessions/m/audio.webm"):
        _write(root / name, SECRET)
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "0")
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(root / "repo"))
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(root / "wiki"))

    def run(env=None):
        session = root / "sessions/m"
        documents = job._model_documents(session, opencode=True, env=env)
        shutil.rmtree(session / ".model-work", ignore_errors=True)
        (session / ".model-work").mkdir()
        notice = documents.copy()
        for folder, _dirs, names in os.walk(session / ".model-work", followlinks=True):
            for name in names:
                assert not (Path(folder) / name).is_symlink()
                assert SECRET.encode() not in (Path(folder) / name).read_bytes(), name

        def opens(path: Path) -> bool:
            copy = documents.copy_of(path)
            return copy != path and copy.is_file()

        return opens, notice

    return root, run


LINK_TARGETS = {
    "outside file": ("outside/secret.txt", False), "recording": ("sessions/m/audio.webm", False),
    "outside folder": ("outside", False), "missing outside file": ("outside/later.txt", False),
    "recording among the documents": ("wiki/talk.WEBM", False), "folder with a link out": ("repo/wiki/leaky", True),
    "folder that links to one with a link out": ("repo/wiki/chain", True), "document": ("wiki/plain.md", True),
    "repository file": ("repo/top.md", False), "folder of documents": ("repo/wiki/docs", True),
    "missing repository file": ("repo/later.md", False),
}


@pytest.mark.parametrize("place, target, hosted", itertools.product(
    ("wiki", "repo/wiki", "repo/wiki/docs/deep"), LINK_TARGETS, ("0", "1")))
def test_a_link_is_followed_only_to_a_shared_document(places, place, target, hosted):
    root, run = places
    for name in ("wiki/plain.md", "repo/wiki/docs/plain.md", "repo/wiki/docs/deep/plain.md",
                 "repo/wiki/leaky/plain.md", "repo/wiki/chain/top.md"):
        _write(root / name)
    _write(root / "wiki/talk.WEBM", SECRET)
    (root / "repo/wiki/leaky/out.md").symlink_to(root / "outside/secret.txt")
    (root / "repo/wiki/chain/next").symlink_to(root / "repo/wiki/leaky")
    behind, followed = LINK_TARGETS[target]
    link = root / place / "연결.md"
    link.symlink_to(root / behind)
    inside = link / ("top.md" if "chain" in behind else "plain.md") if (root / behind).is_dir() else link

    opens, notice = run({"MINUTES_HOSTED_MODE": hosted})

    shared = "wiki" not in (place, behind.partition("/")[0]) or hosted == "0"
    assert opens(inside) is (followed and shared)
    assert opens(root / "repo/wiki/docs/plain.md") and opens(root / "wiki/plain.md") is (hosted == "0")
    assert "repo" not in notice and "wiki" in notice


STORE_FILES = (context.GLOSSARY_LEARNED_FILE, context.GLOSSARY_FILE, context.GLOSSARY_SEED_STATE,
               context.GLOSSARY_LINT_REPORT, context.GLOSSARY_SCOPED_MARK, "glossary.lock", "learned.jsonl.x1.tmp",
               "added-later.json")


@pytest.mark.parametrize("named", ("directly", "through a link", "by the host"))
@pytest.mark.parametrize("store", ("wiki/용어/glossary", "wiki", "repo/wiki/glossary", "repo/wiki", ""))
def test_the_glossary_store_is_kept_out_and_the_pages_around_it_are_copied(places, monkeypatch, store, named):
    root, run = places
    for name in STORE_FILES:
        _write(root / store / name, SECRET)
    pages = [_write(root / name) for name in (
        "wiki/용어/list.txt", "wiki/docs/table.csv", "repo/wiki/docs/table.csv")]
    if store:
        pages.append(_write(root / store / "page.md"))
    pages += [root / "wiki/top.md", root / "repo/wiki/top.md"]
    folder = root / store
    if named == "through a link":
        (root / "other name").symlink_to(folder)
        folder = root / "other name"
    if named == "by the host":
        monkeypatch.delenv("MINUTES_GLOSSARY_DIR")
        monkeypatch.setattr(context, "_glossary_dir_default", lambda env: folder)
    else:
        monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(folder))

    opens, notice = run()

    assert not any(opens(root / store / name) for name in STORE_FILES)
    assert all(map(opens, pages)) and not notice


def test_a_link_to_the_glossary_store_opens_none_of_its_files(places, monkeypatch):
    root, run = places
    store = root / "wiki/glossary"
    _write(store / "learned.jsonl", SECRET)
    _write(store / "page.md")
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(store))
    links = {"wiki/words.md": store / "learned.jsonl", "wiki/glossary/words.md": store / "learned.jsonl",
             "repo/wiki/words": store}
    for name, target in links.items():
        (root / name).symlink_to(target)

    opens, _ = run()

    assert not any(opens(root / name) for name in ("wiki/words.md", "wiki/glossary/words.md", "repo/wiki/words/learned.jsonl"))
    assert opens(root / "repo/wiki/words/page.md")


def test_a_glossary_store_file_named_as_a_project_document_is_not_copied(places, monkeypatch):
    root, _ = places
    learned = _write(root / "store/learned.jsonl", SECRET)
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(learned.parent))
    (root / "sessions/m/.model-work").mkdir()
    documents = model_guard.ModelDocuments(root / "sessions/m", root / "repo", files=[learned, root / "repo/top.md"])
    documents.copy()
    assert not documents.copy_of(learned).is_relative_to(root / "sessions/m")
    assert documents.copy_of(root / "repo/top.md").is_file()


def test_a_run_stops_when_a_folder_cannot_be_listed(places, monkeypatch):
    def unreadable(folder, *, onerror=None, **_):
        onerror(OSError(5, "Input/output error", str(folder)))
        return iter(())

    _, run = places
    monkeypatch.setattr(model_guard.os, "walk", unreadable)
    with pytest.raises(model_guard.ModelInputsRefused):
        run()


@pytest.mark.parametrize("place", ("wiki", "repo/wiki"))
def test_everything_beside_a_link_out_is_copied_and_no_spelling_reaches_the_link(places, place):
    root, run = places
    folder = root / place / "자료"
    kept = [_write(folder / name) for name in ("plain.md", "일반.md", "clean/deep/plain.md", "leaky/plain.md")]
    kept += [_write(folder / "많은 회의" / f"회의 기록 {index:04}.md") for index in range(600)]
    links = [folder / "file.md", folder / "leaky" / "file.md", folder / "files"]
    for link in links:
        link.symlink_to(root / "outside" / ("secret.txt" if link.suffix else ""))

    opens, notice = run()

    assert all(map(opens, [*kept, root / "wiki/top.md", root / "repo/wiki/top.md"]))
    assert not opens(root / "repo/top.md")
    other_spellings = [folder / name for name in (
        "ﬁle.md", "FILE.md", "fıle.md", "leaKy/file.md", "leaky/ﬁle.md", "fileſ/secret.txt", "files/secret.txt")]
    mixed = folder.parent / (unicodedata.normalize("NFD", "자") + "료") / "file.md"
    assert not any(map(opens, [*links, *other_spellings, mixed]))
    assert "wiki/자료, wiki/자료/leaky 폴더의 일부" in notice and str(root) not in notice


def test_a_folder_without_links_out_gives_no_notice(places):
    root, run = places
    (root / "wiki" / "same.md").symlink_to(root / "repo" / "wiki" / "top.md")
    _write(root / "wiki" / "talk.webm", SECRET)
    opens, notice = run()
    assert opens(root / "wiki/same.md") and not opens(root / "wiki/talk.webm") and not notice


@pytest.mark.parametrize("name", ("fi?e.md", "*", "sub\\file.md"))
def test_a_name_that_reads_as_a_pattern_opens_no_link(places, name):
    root, run = places
    try:
        _write(root / "wiki" / name)
    except OSError:
        pytest.skip("the file system refuses this name")
    (root / "wiki" / "sub").mkdir(exist_ok=True)
    links = [root / "wiki" / "file.md", root / "wiki" / "sub" / "file.md"]
    for link in links:
        if not link.exists():
            link.symlink_to(root / "outside/secret.txt")
    opens, notice = run()
    assert opens(root / "wiki" / name) and not any(map(opens, links)) and "wiki" in notice


@pytest.mark.parametrize("place", ("wiki", "repo/wiki"))
def test_a_link_whose_target_is_spelled_differently_leads_to_no_link_out_or_recording(places, place):
    root, run = places
    folder = root / place
    _write(folder / "회의" / "plain.md")
    _write(folder / "docs" / "talk.opus", SECRET)
    (folder / "회의" / "evil.md").symlink_to(root / "outside/secret.txt")
    (folder / "docs" / "evil.md").symlink_to(root / "outside/secret.txt")
    targets = {"nfd": unicodedata.normalize("NFD", "회의"), "upper": "DOCS", "sound.md": "docs/talk.opuſ"}
    for name, target in targets.items():
        (folder / name).symlink_to(target)
    (folder / "chain").symlink_to("UPPER")

    opens, _ = run()

    assert not any(opens(folder / name) for name in ("nfd/evil.md", "upper/evil.md", "chain/evil.md", "sound.md"))
    assert opens(folder / "회의" / "plain.md")


def test_a_name_that_is_not_text_is_copied_and_can_be_told_to_the_user(places):
    root, run = places
    try:
        folder = Path(os.fsdecode(os.fsencode(root / "wiki" / "dir") + b"\xc8\xb8"))
        _write(folder / "plain.md")
    except OSError:
        pytest.skip("the file system refuses this name")
    (folder / "out.md").symlink_to(root / "outside/secret.txt")
    opens, notice = run()
    assert opens(folder / "plain.md") and "wiki" in notice
    notice.encode("utf-8")


def test_a_run_stops_when_the_copy_would_leave_no_room_for_recordings(places, monkeypatch):
    _, run = places
    monkeypatch.setattr(model_guard.shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(1, 1, 1024))
    with pytest.raises(model_guard.ModelInputsRefused, match="저장 공간"):
        run()


def test_a_receipt_may_cite_a_document_by_its_copy(places):
    root, _ = places
    session = root / "sessions/m"
    documents = job._model_documents(session)
    (session / job.OUTPUT_DIR).mkdir(exist_ok=True)
    for cited, allowed in ((root / "wiki/top.md", True), (root / "repo/wiki/top.md", True), (root / "wiki/no.md", False)):
        copy = str(documents.copy_of(cited))
        for source in (copy, str(Path(copy).relative_to(session.resolve()))):
            (session / job.GATE_RECEIPT_FILENAME).write_text(json.dumps({job.GATE_IDS[0]: {"sources": [source]}}))
            assert bool(job.gate_receipt_source_files(session, root / "repo")) is allowed


def test_a_relative_search_script_is_named_so_that_it_runs_from_the_copy(monkeypatch, tmp_path):
    script = _write(tmp_path.resolve() / "tools" / "find.py")
    monkeypatch.setenv("MINUTES_REPO_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("MINUTES_SEARCH_CLI", "python3 tools/find.py")
    monkeypatch.setenv("MINUTES_SEARCH_TOOL_CMD", 'python3 tools/find.py search "q" --top 3')
    assert job.search_tool_cmd() == f'python3 {script} search "q" --top 3'
    assert job._bash_command_allowed(job.search_tool_cmd())
    monkeypatch.setenv("MINUTES_SEARCH_TOOL_CMD", "other-search q")
    assert job.search_tool_cmd() == "other-search q"
