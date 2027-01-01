import json
from urllib.parse import quote

from test_first_run_desktop import Client, serve_desktop
from realminute import web
from realminute.fileio import atomic_write_bytes
from realminute.solo_server import SoloServer
from test_transcript_only_choice import transcriber

UPLOAD = "/api/meetings/attachment?session_id={}&filename=synthetic-note.txt"


def write(client, method, path, body, headers=None):
    sent = {"Origin": client.origin, "X-Requested-With": "XMLHttpRequest", **(headers or {})}
    response, raw = client.raw(method, path, body, sent)
    return response.status, json.loads(raw)


def remove(client, sid, name, headers=None):
    body = json.dumps({"session_id": sid, "attachment_id": name}).encode()
    return write(client, "DELETE", "/api/meetings/attachment", body, headers)


def start_meeting(client):
    status, started = write(client, "POST", "/api/meetings/start", json.dumps({"title": "축제"}).encode())
    assert status == 200, started
    return started["session_id"]


def upload(client, sid, headers=None):
    return write(client, "POST", UPLOAD.format(quote(sid)), b"synthetic attachment", headers)


def listed(client, sid):
    return client.call("GET", f"/api/meetings/attachments?session_id={quote(sid)}")[1]["attachments"]


def test_an_attachment_can_be_added_read_and_removed():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        sid = start_meeting(client)

        status, added = upload(client, sid)
        assert status == 200, added
        name = added["attachment_id"]
        assert name == "inputs/attachments/synthetic-note.txt"
        assert listed(client, sid) == [name]
        response, raw = client.raw("GET", f"/api/meetings/attachment?session_id={quote(sid)}&attachment_id={name}")
        assert (response.status, raw) == (200, b"synthetic attachment")

        status, removed = remove(client, sid, name)
        assert status == 200, removed
        assert listed(client, sid) == []

    serve_desktop(check)


def test_attachment_writes_stay_closed_to_other_origins_and_signed_out_callers():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        sid = start_meeting(client)
        name = upload(client, sid)[1]["attachment_id"]
        for headers in ({"Origin": "http://evil.example"}, {"Host": "evil.example"},
                        {"Sec-Fetch-Site": "cross-site"}, {"X-Forwarded-Proto": "https"},
                        {"X-Requested-With": ""}, {"Cookie": ""}):
            refused = 401 if "Cookie" in headers else 403
            assert upload(client, sid, headers)[0] == refused, headers
            assert remove(client, sid, name, headers)[0] == refused, headers
        assert listed(client, sid) == [name]

    serve_desktop(check)


def test_adding_and_removing_an_attachment_leaves_the_transcript_as_transcribed(monkeypatch):
    monkeypatch.setattr(SoloServer, "_run_transcribe_process", lambda server, cmd, *args: transcriber(cmd))

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        sid = start_meeting(client)
        backend = web._MEET_BACKEND
        session = backend.session_manager.get_session_for_write(sid)
        atomic_write_bytes(session.audio_path, b"synthetic")
        backend.job_store.create("job", sid, "minutes", {"operation": "transcript_only"})
        backend.run_minutes_job("job", sid, False, {}, None, operation="transcript_only")
        transcribed = session.bundle_path.read_bytes()
        assert transcribed

        name = upload(client, sid)[1]["attachment_id"]
        assert session.bundle_path.read_bytes() == transcribed
        status, removed = remove(client, sid, name)
        assert status == 200, removed
        assert session.bundle_path.read_bytes() == transcribed

    serve_desktop(check)
