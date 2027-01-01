from __future__ import annotations

import os
import time
from urllib.parse import quote

import pytest

from realminute import access
from realminute.job import JobStore, save_minutes_version
from realminute.recording.manager import SessionManager
from test_desktop_cli import Stub, answer
from test_recording import VALID_MINUTES_A
from test_solo_accounts import ADMIN, Person, invite, running, set_address, turn_sign_in_on
from test_solo_contract import Install

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses shell stubs and POSIX file locks")

ACCOUNTS = ("viewer", "stranger", "guest", "admin", "member", "owner")
QUESTIONS = [{"id": "q1", "question": "견적 담당자는 누구입니까?"}]


def verdict(reply) -> str:
    status, error = reply[0], str(reply[2].get("error") or "")
    if error == "이 설치에서는 사용할 수 없습니다.":
        return "install"
    if status == 404 and error == "녹음 세션을 찾을 수 없습니다.":
        return "hidden"
    if status == 403 and (reply[2].get("block") == "caption-forbidden" or "권한이 없습니다" in error):
        return "forbidden"
    return "through"


def row(owner, member, viewer):
    return {"owner": owner, "member": member, "viewer": viewer,
            "stranger": "hidden", "guest": "hidden", "admin": "hidden"}


EDIT = row("through", "through", "forbidden")
MANAGE = row("through", "forbidden", "forbidden")
RECORDER = row("through", "forbidden", "forbidden")


class Meeting:
    def __init__(self, root, *, viewer=False):
        self.viewer = viewer
        self.install = Install(root)
        tools = self.install.root / "bin"
        self.claude = Stub(tools)
        self.claude.set(events=answer(VALID_MINUTES_A))
        turn_sign_in_on(self.install)
        with running(self.install) as server:
            admin = Person(server, ADMIN["email"])
            set_address(admin)
            for name in ACCOUNTS:
                if name != "admin":
                    group = "guest" if name == "guest" else "admin" if viewer and name == "viewer" else "user"
                    invite(admin, server, f"{name}@example.com", [group])
            owner = Person(server, "owner@example.com").id
            member = Person(server, "member@example.com").id
        recordings = self.install.data / "recordings"
        access.change_projects(recordings, lambda data: data.update(
            projects={"p1": {"name": "Demo project", "members": [member], "removed": {}}}))
        self.sid, self.version = self.meeting(recordings, owner)
        self.asked, _ = self.meeting(recordings, owner)
        jobs = JobStore(recordings / "_jobs")
        jobs.create("asked", self.asked, "minutes", {})
        jobs.update("asked", stage="awaiting_answer", result={"questions": QUESTIONS, "pending_resume": {}})

    def meeting(self, recordings, owner, project_id="p1"):
        session = SessionManager(base_dir=recordings).create_session(
            title="합성 회의", owner=owner, status="completed", meeting_date="2026-12-25",
            project_source="fixed", project_id=project_id)
        session.status = session.transcribe_status = "completed"
        session.bundle_path.write_text('{"segments": [{"start": 0, "end": 1, "text": "합성 발언"}]}',
                                       encoding="utf-8")
        version = save_minutes_version(session.session_dir, VALID_MINUTES_A, {}, None, [],
                                            "review_pending")["version"]
        session.minutes_current_version, session.review_stage = version, "review_pending"
        session._save_metadata()
        return session.session_id, version

    def sent(self) -> bool:
        return self.claude.ran() is not None

    def people(self, server):
        people = {name: Person(server, ADMIN["email"] if name == "admin" else f"{name}@example.com",
                               "this_pc" if name == "admin" else "https")
                  for name in ACCOUNTS}
        for sid in (self.sid, self.asked) if self.viewer else ():
            assert people["viewer"].post("/api/meetings/access", {
                "session_id": sid, "user": people["viewer"].id, "role": "viewer"})[0] == 200
        return people

    def ai_routes(self):
        return {
            "review/resume": {"session_id": self.sid, "version": self.version},
            "answer": {"job_id": "asked", "answers": [{"id": "q1", "answer": "김하늘"}]},
            "revise": {"session_id": self.sid, "request_text": "짧게"},
        }


def consent(person, provider="claude"):
    status, _, payload = person.post("/api/authoring", {"provider": provider, "consent": True, "auto": False})
    assert status == 200, payload


def settle(person, reply):
    job = reply[2].get("job_id")
    for _ in range(200 if job else 0):
        stage = person.get(f"/api/meetings/job?job_id={quote(job)}")[2]["job"]["stage"]
        if stage not in ("queued", "running", "authoring"):
            return stage
        time.sleep(.1)


def test_every_account_gets_the_team_servers_verdict_and_nothing_is_sent_without_a_press(tmp_path):
    meeting = Meeting(tmp_path, viewer=True)
    sid = meeting.sid
    table = {
        **{name: (body, EDIT) for name, body in meeting.ai_routes().items()},
        "questions/dismiss": ({"session_id": sid}, EDIT),
        "info/undo": ({"session_id": sid, "change_id": "none", "direction": "undo"}, EDIT),
        "photo/delete": ({"session_id": sid, "photo": "001.jpg"}, EDIT),
        "wiki/request": ({"session_id": sid}, MANAGE),
        "wiki/approve": ({"session_id": sid, "request_id": "none"}, MANAGE),
        "wiki/resume": ({"session_id": sid, "request_id": "none"}, MANAGE),
        "caption-input/open": ({"session_id": sid}, RECORDER),
        "captions/translation": ({"session_id": sid, "run": "0" * 32}, RECORDER),
    }
    with running(meeting.install) as server:
        people = meeting.people(server)
        consent(people["admin"])
        for route, (body, expected) in table.items():
            got = {name: verdict(people[name].post(f"/api/meetings/{route}", body)) for name in ACCOUNTS}
            assert got == expected, route
    assert not meeting.sent()


def test_outside_ai_runs_only_for_an_editor_who_pressed_what_the_administrator_allowed(tmp_path):
    meeting = Meeting(tmp_path, viewer=True)
    pressed = {"choice": "claude", "sends_to": ["claude"]}
    presses = {"no press": None, "nowhere": {"choice": "claude", "sends_to": []},
               "another AI": {"choice": "opus", "sends_to": ["claude"]}, "pressed": pressed}
    with running(meeting.install) as server:
        people = meeting.people(server)

        last = []

        def post(name, route, shown):
            body = meeting.ai_routes()[route]
            reply = people[name].post(f"/api/meetings/{route}",
                                      body if shown is None else {**body, "author_choice": shown})
            settle(people["owner"], reply)
            last[:] = [reply[2]]
            return reply[0]

        never_allowed = {(name, route, label): post(name, route, shown)
                         for name in ("member", "owner") for route in meeting.ai_routes()
                         for label, shown in presses.items()}
        assert set(never_allowed.values()) == {409}, never_allowed
        assert not meeting.sent()

        consent(people["admin"])
        refused = {(name, route, label): post(name, route, shown)
                   for name in ("member", "owner") for route in meeting.ai_routes()
                   for label, shown in presses.items() if label != "pressed"}
        assert set(refused.values()) == {409}, refused
        outsiders = {(name, route): post(name, route, pressed)
                     for name in ("viewer", "stranger", "guest", "admin") for route in meeting.ai_routes()}
        assert outsiders == {(name, route): 403 if name == "viewer" else 404 for name, route in outsiders}
        assert not meeting.sent()

        for name, route in (("member", "review/resume"), ("member", "answer"), ("owner", "revise")):
            (meeting.install.root / "bin" / "run.json").unlink(missing_ok=True)
            got = post(name, route, pressed)
            assert got in (200, 202), (name, route, got, last)
            assert meeting.sent(), (name, route)


def test_the_owner_publishes_to_the_chosen_wiki_folder(tmp_path):
    meeting = Meeting(tmp_path)
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with running(meeting.install) as server:
        people = meeting.people(server)
        assert people["admin"].post("/api/wiki-folder", {"dir": str(wiki)})[0] == 200
        status, _, payload = people["owner"].post("/api/meetings/minutes/edit", {
            "session_id": meeting.sid, "base_version": meeting.version,
            "minutes": VALID_MINUTES_A.replace("A 결정", "고친 결정")})
        assert status == 200, payload
        status, _, payload = people["owner"].post("/api/meetings/wiki/request", {"session_id": meeting.sid})
        assert status in (200, 202), payload
        for _ in range(200):
            if list(wiki.rglob("*.md")):
                break
            time.sleep(.1)
    assert list(wiki.rglob("*.md")) and not meeting.sent()


def test_only_the_administrator_and_those_they_name_make_projects_and_add_members(tmp_path):
    meeting = Meeting(tmp_path)
    with running(meeting.install) as server:
        people = meeting.people(server)
        admin = people["admin"]
        invite(Person(server, ADMIN["email"]), server, "creator@example.com", ["user"])
        people["creator"] = Person(server, "creator@example.com", "https")
        member = people["member"].id

        def create(person):
            return person.post("/api/meetings/projects", {"label": "합성 프로젝트"})

        def add(person, pid):
            return person.post("/api/meetings/projects/members",
                               {"project_id": pid, "user": member, "member": True})[0]

        def grant(person):
            return person.post("/api/meetings/projects/creators",
                               {"user": people["creator"].id, "creator": True})[0]

        def offered(person):
            status, _, payload = person.get("/api/meetings/projects")
            assert status == 200, payload
            return payload.get("can_manage", False), person.get("/api/meetings/projects/manage")[0]

        refused = [name for name in people if name != "admin"]
        for name in refused:
            person = people[name]
            assert (offered(person), create(person)[0], add(person, "p1"), grant(person)) == (
                (False, 403), 403, 403, 403), name

        assert offered(admin) == (True, 200)
        status, _, made = create(admin)
        assert status == 200, made
        assert (add(admin, made["id"]), grant(admin)) == (200, 200)
        assert made["id"] in [p["id"] for p in people["member"].get("/api/meetings/projects")[2]["projects"]]

        creator = people["creator"]
        assert offered(creator) == (True, 200)
        status, _, own = create(creator)
        assert status == 200, own
        assert (add(creator, own["id"]), add(creator, made["id"]), add(creator, "p1"), grant(creator)) == (
            200, 403, 403, 403)


def test_a_new_projects_minutes_reach_the_wiki_once_someone_else_can_see_them(tmp_path):
    meeting = Meeting(tmp_path)
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with running(meeting.install) as server:
        people = meeting.people(server)
        admin = people["admin"]
        assert admin.post("/api/wiki-folder", {"dir": str(wiki)})[0] == 200
        status, _, made = admin.post("/api/meetings/projects", {"label": "합성 프로젝트"})
        assert status == 200, made
    sid, version = meeting.meeting(meeting.install.data / "recordings", admin.id, made["id"])
    with running(meeting.install) as server:
        people = meeting.people(server)
        admin = people["admin"]
        status, _, payload = admin.post("/api/meetings/minutes/edit", {
            "session_id": sid, "base_version": version, "minutes": VALID_MINUTES_A.replace("A 결정", "고친 결정")})
        assert status == 200, payload
        status, _, payload = admin.post("/api/meetings/wiki/request", {"session_id": sid})
        assert (status, payload.get("block")) == (409, "private"), payload
        status, _, payload = admin.post("/api/meetings/projects/members",
                                        {"project_id": made["id"], "user": people["member"].id, "member": True})
        assert status == 200, payload
        status, _, payload = admin.post("/api/meetings/wiki/request", {"session_id": sid})
        assert status in (200, 202), payload
        for _ in range(200):
            if list(wiki.rglob("*.md")):
                break
            time.sleep(.1)
    assert list(wiki.rglob("*.md")) and not meeting.sent()


def test_deleting_a_photo_says_this_server_has_none(tmp_path):
    meeting = Meeting(tmp_path)
    with running(meeting.install) as server:
        owner = meeting.people(server)["owner"]
        status, _, payload = owner.post("/api/meetings/photo/delete", {"session_id": meeting.sid, "photo": "001.jpg"})
    assert status == 400 and payload["error"] == "이 서버에는 사진이 없습니다.", (status, payload)


def test_the_administrator_is_told_when_a_setting_would_have_no_effect(tmp_path):
    meeting = Meeting(tmp_path)
    with running(meeting.install) as server:
        admin = meeting.people(server)["admin"]
        data = meeting.install.data
        before = sorted(path for name in ("projects.json", "authoring_choices.json") for path in data.rglob(name))
        reply = admin.post("/api/meetings/authoring-choices", {"default": "opus"})[0]
        after = sorted(path for name in ("projects.json", "authoring_choices.json") for path in data.rglob(name))
    assert (reply, after) == (403, before)


def test_no_ai_list_menu_is_offered_where_saving_it_is_refused(tmp_path):
    meeting = Meeting(tmp_path)
    with running(meeting.install) as server:
        status, _, listing = meeting.people(server)["admin"].get("/api/meetings/authoring-choices")
    assert status == 200 and "settings" not in listing, (status, listing)
