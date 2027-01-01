from __future__ import annotations

import itertools
import fnmatch
import json
import os
import subprocess
import sys

import pytest

from realminute import context, glossary_layers, job, model_guard, transcribe, web
from realminute.context import GlossaryStore, Scope
from realminute.recording import RecordingServer

OWNER, BOB, CAROL, GUEST, ADMIN, FIRST_ADMIN = "alice", "bob", "carol", "gina", "root", "first"
UNLISTED = "ghost"
PEOPLE = [{"id": uid, "groups": groups, "status": "active"} for uid, groups in (
    (OWNER, ["sales"]), (BOB, ["sales"]), (CAROL, ["design"]), (GUEST, ["guest"]), (ADMIN, ["admin"]),
    (FIRST_ADMIN, ["admin"]))]
CLOSED = Scope(("company",), None)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path / "glossary"))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")
    monkeypatch.delenv(glossary_layers.LAYERS_ENV, raising=False)
    yield World(tmp_path)
    web.configure_access(enabled=False)


class World:
    def __init__(self, tmp_path):
        self.root = tmp_path / "recordings"
        self.glossary = tmp_path / "glossary"
        self.count = 0
        self.server = None

    def sign_in(self, enabled=True, people=True, inactive=()):
        web.configure_access(enabled=enabled, admin_groups=["admin"], inactive=lambda: list(inactive),
                             people=(lambda: PEOPLE) if people else None)

    def start(self):
        if self.server:
            self.server.shutdown()
        self.server = RecordingServer("127.0.0.1", 0, self.root, bind=False)
        return self.server

    def projects(self, **data):
        (self.root / "_access").mkdir(parents=True, exist_ok=True)
        (self.root / "_access" / "projects.json").write_text(json.dumps(data), encoding="utf-8")

    def grants(self, session, grants):
        (self.root / "_access").mkdir(parents=True, exist_ok=True)
        (self.root / "_access" / f"{session.session_id}.json").write_text(
            json.dumps({"grants": grants}), encoding="utf-8")

    def meeting(self, owner=OWNER, project_id="", handed_to=None, prepared_by=None):
        self.count += 1
        session = self.server.session_manager.create_session(
            title=f"데모 회의 {self.count}", project="데모 사업", owner=owner,
            project_source="fixed" if project_id else "etc", project_id=project_id)
        session.handed_to, session.prepared_by = handed_to, prepared_by
        session._save_metadata()
        return session

    def learn(self, session, canonical, misheard, note=""):
        version = session.session_dir / "minutes" / "v1"
        version.mkdir(parents=True, exist_ok=True)
        (version / "glossary_learned.json").write_text(json.dumps(
            [{"canonical": canonical, "kind": "인물", "misheard": [misheard], "evidence": note}]), encoding="utf-8")
        report = job.harvest_glossary_learned(session.session_dir, 1, session.session_id, answers=[canonical])
        assert "error" not in report
        return report

    def handed_to_models(self, session):
        scope = glossary_layers.scope_for(session.session_dir)
        (session.session_dir / job.BUNDLE_FILE_NAME).write_text(
            "## [상세 전사 세그먼트]\n솜차이 케오마니 참석\n", encoding="utf-8")
        env = {"MINUTES_GLOSSARY_BRIDGE": "1", "MINUTES_VOCAB_PROVIDER": "glossary",
               "MINUTES_GLOSSARY_DIR": str(self.glossary)}
        return "\n".join([
            job.glossary_hint_clause({"project": "데모 사업"}, session_dir=session.session_dir),
            job.glossary_bridge_clause(session.session_dir, env=env),
            *transcribe.extract_custom_vocabulary(layers=scope.read),
            job.build_prompt_text({}, {"project": "데모 사업"}, session_dir=session.session_dir),
            job.build_review_prompt_text({}, {"project": "데모 사업"}, 1, 2, session_dir=session.session_dir),
        ])


def _expected(kind, owner, owner_sees, others):
    sees = owner in (OWNER, UNLISTED) and owner_sees
    # A viewer grant opens nothing for anyone but an administrator; members see through the project.
    viewers = ([owner] if sees else []) + (list(others) if kind == "project" else [])
    read = ("company",) + ((f"user:{viewers[0]}",) if len(viewers) == 1 else ())
    general = owner == OWNER
    if kind == "project":
        return Scope(read, "company" if general else None)
    return Scope(read, f"user:{owner}" if general and owner_sees else None)


@pytest.mark.parametrize("kind", ("project", "private"))
def test_every_meeting_shape_learns_and_reads_the_right_layers(world, kind):
    world.sign_in()
    world.start()
    cells = itertools.product((OWNER, GUEST, UNLISTED, "익명"), (True, False), ((), (BOB,), (BOB, CAROL)))
    for owner, owner_sees, others in cells:
        removed = {} if owner_sees else {owner: "2026-01-01T00:00:00+00:00"}
        if kind == "project":
            members = ([owner] if owner_sees else []) + list(others) or [GUEST]
            world.projects(projects={"p": {"members": members, "removed": removed}})
            session = world.meeting(owner=owner, project_id="p")
        else:
            world.projects(projects={"p": {"members": [], "removed": removed}})
            session = world.meeting(owner=owner, project_id="" if owner_sees else "p")
            world.grants(session, [{"user": uid, "role": "viewer"} for uid in others])
        cell = (kind, owner, owner_sees, others)
        scope = glossary_layers.scope_for(session.session_dir)
        assert scope == _expected(*cell), cell
        assert not any(layer.startswith("dept:") for layer in scope.read), cell
        assert f"user:{GUEST}" not in (*scope.read, scope.write), cell
        if kind == "private":
            assert scope.write != "company", cell
        if owner != OWNER:
            assert scope.write is None, cell


@pytest.mark.parametrize("project_id", ("", "p"))
@pytest.mark.parametrize("broken", ("grants", "projects", "metadata"))
def test_nothing_is_learned_when_the_meeting_cannot_be_judged(world, project_id, broken):
    world.sign_in()
    world.start()
    world.projects(projects={"p": {"members": [OWNER]}})
    session = world.meeting(project_id=project_id)
    path = {"grants": world.root / "_access" / f"{session.session_id}.json",
            "projects": world.root / "_access" / "projects.json",
            "metadata": session.session_dir / "metadata.json"}[broken]
    path.write_text("{", encoding="utf-8")
    assert glossary_layers.scope_for(session.session_dir) == CLOSED


def test_a_folder_that_is_not_a_meeting_of_this_server_is_closed(world, tmp_path):
    world.sign_in()
    world.start()
    session = world.meeting()
    copy = tmp_path / "shadow" / session.session_id
    copy.mkdir(parents=True)
    (copy / "metadata.json").write_bytes((session.session_dir / "metadata.json").read_bytes())
    assert glossary_layers.scope_for(copy) == CLOSED
    assert glossary_layers.scope_for(None) == CLOSED


@pytest.mark.parametrize("project_id, handed_to", itertools.product(("", "p"), (None, {"id": ""}, {"id": BOB})))
def test_without_sign_in_every_meeting_uses_the_company_layer(world, project_id, handed_to):
    world.sign_in(enabled=False)
    world.start()
    world.projects(projects={"p": {"members": [OWNER]}})
    session = world.meeting(project_id=project_id, handed_to=handed_to)
    assert glossary_layers.scope_for(session.session_dir) == Scope()


def test_owner_follows_who_prepared_or_was_handed_the_meeting(world):
    world.sign_in()
    world.start()
    prepared = world.meeting(owner=GUEST, prepared_by={"id": OWNER})
    handed = world.meeting(owner=GUEST, handed_to={"id": BOB})
    open_to_two_admins = world.meeting(owner=GUEST, handed_to={"id": ""})
    assert glossary_layers.scope_for(prepared.session_dir).write == f"user:{OWNER}"
    assert glossary_layers.scope_for(handed.session_dir).write == f"user:{BOB}"
    assert glossary_layers.scope_for(open_to_two_admins.session_dir) == CLOSED


@pytest.mark.parametrize("grant", ({"group": "admin", "role": "viewer"}, {"user": ADMIN, "role": "editor"},
                                   {"user": ADMIN, "role": "viewer"}))
def test_a_second_viewer_stops_the_owners_words_from_being_read(world, grant):
    world.sign_in()
    world.start()
    session = world.meeting()
    world.grants(session, [grant])
    assert glossary_layers.scope_for(session.session_dir) == Scope(("company",), f"user:{OWNER}")


def test_without_an_account_list_a_group_grant_counts_as_unknown_viewers(world):
    world.sign_in(people=False)
    world.start()
    session = world.meeting()
    assert glossary_layers.scope_for(session.session_dir).read == ("company", f"user:{OWNER}")
    world.grants(session, [{"group": "sales", "role": "viewer"}])
    assert glossary_layers.scope_for(session.session_dir).read == ("company",)


def test_an_inactive_owner_learns_nothing_privately(world):
    world.sign_in(inactive=[OWNER])
    world.start()
    session = world.meeting()
    assert glossary_layers.scope_for(session.session_dir) == CLOSED


def test_private_words_reach_only_the_meeting_their_owner_alone_can_open(world, monkeypatch, capsys):
    world.sign_in()
    world.start()
    world.projects(projects={"p": {"members": [OWNER, BOB]}})
    mine = world.meeting()
    world.learn(mine, "Somchai Keomany", "솜차이", note="비공개상사 부장")
    private_words = ("Somchai", "솜차이≈", "솜차이→", "비공개상사")

    assert "Somchai" in world.handed_to_models(mine) and "비공개상사" in world.handed_to_models(mine)
    assert "Somchai Keomany" in transcribe.extract_custom_vocabulary(layers=(f"user:{OWNER}",))
    shared = world.meeting(project_id="p")
    theirs = world.meeting(owner=BOB)
    guests = world.meeting(owner=GUEST, handed_to={"id": ""})
    granted = world.meeting()
    world.grants(granted, [{"user": ADMIN, "role": "viewer"}])
    for session in (shared, theirs, guests, granted):
        text = world.handed_to_models(session)
        assert not [word for word in private_words if word in text]
    bundle = mine.session_dir / job.BUNDLE_FILE_NAME
    for argv in (["list", "--all"], ["terms", "데모"], ["hints", "데모"], ["bridge", str(bundle)]):
        assert context.main(["glossary", *argv]) == 0
    assert "Keomany" not in capsys.readouterr().out
    assert [r["layer"] for r in GlossaryStore(world.glossary).records([f"user:{OWNER}"])] == [f"user:{OWNER}"]


def test_project_words_are_shared_and_a_guests_meeting_teaches_nothing(world):
    world.sign_in()
    world.start()
    world.projects(projects={"p": {"members": [OWNER, BOB]}})
    world.learn(world.meeting(project_id="p"), "Zephyr", "제퍼")
    world.learn(world.meeting(owner=GUEST, project_id="p"), "Quartz", "쿼츠")
    world.learn(world.meeting(owner=GUEST), "Harbor", "하버")
    layers = ("company", f"user:{OWNER}", f"user:{GUEST}")
    records = GlossaryStore(world.glossary).records(layers)
    assert [(r["entry"]["canonical"], r["layer"]) for r in records] == [("Zephyr", "company")]
    assert "Zephyr" in world.handed_to_models(world.meeting(owner=BOB))


def test_a_persons_correction_is_learned_in_the_owners_layer(world):
    world.sign_in()
    world.start()
    session = world.meeting()
    text = "# 회의\n\n참석자: 홍길동 부장\n"
    job.harvest_user_edit_glossary(text, text.replace("홍길동", "홍길순"), session.session_id,
                                   session_dir=session.session_dir)
    store = GlossaryStore(world.glossary)
    assert [r["layer"] for r in store.records([f"user:{OWNER}"])] == [f"user:{OWNER}"]
    assert store.records(["company"]) == []


def test_the_transcriber_process_is_told_which_layers_to_read(world):
    world.sign_in()
    server = world.start()
    session = world.meeting()
    script = f"import os; print(os.environ['{glossary_layers.LAYERS_ENV}'])"
    run = server._run_transcribe_process([sys.executable, "-c", script], "job", session, session.session_dir / "a")
    assert json.loads(run.stdout) == ["company", f"user:{OWNER}"]
    world.learn(session, "Zephyr", "제퍼")
    env = {**os.environ, glossary_layers.LAYERS_ENV: run.stdout.strip()}
    code = "from realminute import transcribe; print(transcribe.extract_custom_vocabulary())"
    told = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert "Zephyr" in told.stdout
    env.pop(glossary_layers.LAYERS_ENV)
    untold = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert "Zephyr" not in untold.stdout


def test_an_outside_provider_is_never_taught_private_words(world):
    taught = []

    class Outside:
        name = "outside"

        def learn(self, entries, source="learned"):
            taught.extend(entries)
            return {}

    context.register_vocabulary_provider("outside-test", lambda env, root: Outside())
    env = {"MINUTES_VOCAB_PROVIDER": "outside-test"}
    assert glossary_layers.learner_for(Scope(write=f"user:{OWNER}"), env) is None
    assert glossary_layers.learner_for(CLOSED, env) is None
    assert glossary_layers.learner_for(Scope(), env).name == "outside"


def _layers_by_word(world):
    path = world.glossary / context.GLOSSARY_LEARNED_FILE
    return {line["entry"]["canonical"]: (line["layer"], bool(line.get("unscoped")))
            for line in map(json.loads, path.read_text(encoding="utf-8").splitlines())}


def _learn_alone(world):
    world.sign_in(enabled=False)
    world.start()
    world.projects(projects={"p": {"members": [OWNER, BOB]}}, orphan_owner=FIRST_ADMIN)
    sessions = {"Project": world.meeting(project_id="p"), "Private": world.meeting(),
                "Guest": world.meeting(owner=GUEST), "Deleted": world.meeting()}
    for name, session in sessions.items():
        world.learn(session, f"{name}word", f"{name}heard")
    (sessions["Deleted"].session_dir / "metadata.json").unlink()
    return sessions


def test_turning_sign_in_on_moves_words_learned_alone(world):
    sessions = _learn_alone(world)
    world.sign_in()
    world.start()
    moved = {"Projectword": ("company", False), "Privateword": (f"user:{OWNER}", False),
             "Guestword": (f"user:{FIRST_ADMIN}", False), "Deletedword": (f"user:{FIRST_ADMIN}", False)}
    assert _layers_by_word(world) == moved
    world.start()
    assert _layers_by_word(world) == moved
    assert "Privateword" not in world.handed_to_models(world.meeting(owner=BOB))
    assert "Privateword" in world.handed_to_models(sessions["Private"])

    world.sign_in(enabled=False)
    world.start()
    assert "Privateword" not in world.handed_to_models(sessions["Private"])
    world.learn(sessions["Private"], "Laterword", "later")
    assert _layers_by_word(world)["Laterword"] == ("company", True)
    world.sign_in()
    world.start()
    assert _layers_by_word(world)["Laterword"] == (f"user:{OWNER}", False)


def test_sign_in_turned_on_after_the_server_started_still_moves_the_words(world):
    sessions = _learn_alone(world)
    world.sign_in()
    assert _layers_by_word(world)["Privateword"] == (f"user:{OWNER}", False)
    assert GlossaryStore(world.glossary).load()[0].canonical == "Projectword"
    assert len(GlossaryStore(world.glossary).load()) == 1
    assert "Privateword" in world.handed_to_models(sessions["Private"])


def test_unjudged_words_stay_unread_when_rescoping_fails(world, monkeypatch):
    _learn_alone(world)
    before = (world.glossary / context.GLOSSARY_LEARNED_FILE).read_bytes()

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(context, "atomic_write_bytes", fail)
    world.sign_in()
    world.start()
    assert (world.glossary / context.GLOSSARY_LEARNED_FILE).read_bytes() == before
    assert GlossaryStore(world.glossary).load() == []


@pytest.mark.parametrize("state", ("running", "undoing", "undone"))
def test_words_wait_until_the_project_move_has_finished(world, state):
    _learn_alone(world)
    (world.root / "_access" / "migration.json").write_text(json.dumps({"state": state}), encoding="utf-8")
    world.sign_in()
    world.start()
    assert set(_layers_by_word(world).values()) == {("company", True)}
    assert GlossaryStore(world.glossary).load() == []


def test_the_writing_model_may_not_open_the_learned_log(world, tmp_path):
    for config in (job.build_authoring_env({}), job._server_authoring_env()):
        for agent in json.loads(config["OPENCODE_CONFIG_CONTENT"])["agents"].values():
            matched = [rule["effect"] for rule in agent["permissions"] if rule["action"] == "read"
                       and fnmatch.fnmatchcase("/words/" + context.GLOSSARY_LEARNED_FILE, rule["resource"])]
            assert matched[-1] == "deny"
    args = model_guard.claude_access_args(tmp_path)
    denied = json.loads(args[args.index("--settings") + 1])["permissions"]["deny"]
    assert any(rule.startswith("Read(") and rule.endswith(f"/{context.GLOSSARY_LEARNED_FILE})")
               for rule in denied)
