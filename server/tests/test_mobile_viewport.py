import re
from pathlib import Path

from realminute import solo, teamserver

VIEWPORT = re.compile(r'<meta name="viewport" content="([^"]+)"')


def _handler():
    handler = object.__new__(teamserver.TeamHandler)
    handler.settings = {"admin_groups": [], "secret": "synthetic", "mode": "no-login"}
    handler._is_local = lambda: False
    handler._meet_developer = lambda: False
    handler._meet_may_back_up = lambda: False
    handler._csrf = lambda uid: ""
    return handler


def _assert_zoom_blocked(html):
    match = VIEWPORT.search(html)
    assert match, "HTML shell has a viewport meta"
    content = match.group(1)
    assert "maximum-scale=1.0" in content, content
    assert "user-scalable=no" in content, content


def test_served_shells_block_zoom():
    handler = _handler()
    pages = [handler._page({"email": "owner@example.com", "id": "owner@example.com"}), solo.LOGIN]
    captured = []
    handler._write = lambda status, body, mime: captured.append(body.decode("utf-8"))
    handler._write_auth_screen("login", "/")
    pages.extend(captured)
    pages.append(Path(teamserver.__file__).with_name("offline-worker.js").read_text(encoding="utf-8"))
    assert len(pages) == 4
    for page in pages:
        _assert_zoom_blocked(page)
