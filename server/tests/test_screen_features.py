import json
import re
from types import SimpleNamespace

from test_first_run_desktop import Client, serve_desktop
from realminute import teamserver, web


def features(page):
    return re.search(r'data-features="([^"]*)"', page).group(1).split()


def test_personal_screen_lists_what_it_can_do():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        assert features(client.page) == [
            "review", "materials", "wiki", *web.PRODUCT_FEATURES, "backup", "hwpx"]
        assert "data-extractive" not in client.page

    serve_desktop(check)


def test_personal_server_accepts_the_requests_its_screen_offers():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        meeting = {"session_id": "no-such-meeting", "track_id": "no-such-meeting"}
        for path, payload in (
                ("/api/meetings/hwpx/render", meeting),
                ("/api/meetings/recovery/analyze?session_id=no-such-meeting&track_id=no-such-meeting", meeting),
                ("/api/meetings/recovery/apply", {**meeting, "confirm": True, "candidate_id": "0" * 32})):
            asked = {"Origin": origin, "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"}
            response, body = client.raw("POST", path, json.dumps(payload).encode(), asked)
            assert response.status == 404, (path, response.status, body)
            del asked["X-Requested-With"]
            assert client.raw("POST", path, json.dumps(payload).encode(), asked)[0].status == 403, path

    serve_desktop(check)


def test_hwpx_is_offered_only_where_it_can_be_rendered(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "REPO_ROOT", tmp_path)
    assert not web.hwpx_available()
    monkeypatch.setattr(web, "REPO_ROOT", None)
    assert not web.hwpx_available()


def test_team_screen_offers_photos_only_where_they_can_be_stored(monkeypatch):
    handler = SimpleNamespace(_is_local=lambda: True, settings={"admin_groups": ["ops"]}, _csrf=lambda uid: "t",
                              _meet_developer=lambda: False, _meet_may_back_up=lambda: False)
    who = {"id": "u1", "email": "member@example.com", "groups": []}

    def offered(photos):
        monkeypatch.setattr(web, "meeting_photos", photos)
        return features(teamserver.TeamHandler._page(handler, who))

    assert "photo" not in offered(teamserver._NoPhotos())
    listed = offered(SimpleNamespace())
    assert {"photo", "review", "materials", "wiki"} <= set(listed)
