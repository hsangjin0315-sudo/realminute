from __future__ import annotations

import re

from test_solo_accounts import ADMIN, Install, Person, call, running, turn_sign_in_on


def offered(page):
    return set(re.search(r'data-features="([^"]*)"', page).group(1).split())


def shown_signed_out(server):
    status, _, body = server.raw("GET", "/", cookie=server.cookie)
    assert status == 200
    return offered(body.decode())


def save_folder(server, folder):
    status, _, reply = call(server, "POST", "/api/wiki-folder", {"dir": str(folder)},
                            cookie=server.cookie, csrf=server.csrf)
    assert status == 200, reply


def test_wiki_settings_keep_the_path_when_the_folder_moves_and_returns(tmp_path):
    folder = tmp_path / "wiki"
    folder.mkdir()
    with running(Install(tmp_path), desktop=True) as server:
        server.sign_in()
        save_folder(server, folder)
        moved = folder.rename(tmp_path / "moved")
        for connected in (False, True):
            if connected:
                moved.rename(folder)
            status, _, reply = call(server, "GET", "/api/wiki-folder", cookie=server.cookie)
            assert status == 200
            assert reply == {"ok": True, "dir": str(folder), "connected": connected}
            assert "wiki-menu" in shown_signed_out(server)


def test_the_wiki_menu_appears_once_a_folder_is_chosen(tmp_path, tmp_path_factory):
    folder = tmp_path_factory.mktemp("wiki")
    install = Install(tmp_path)
    with running(install, desktop=True) as server:
        server.sign_in()
        assert "wiki-menu" not in shown_signed_out(server)
        save_folder(server, folder)
        assert "wiki-menu" in shown_signed_out(server)
        status, _, reply = call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                                cookie=server.cookie, csrf=server.csrf)
        assert status == 200, reply
    with running(install, desktop=True) as server:
        status, _, body = server.raw("GET", "/", cookie=Person(server, ADMIN["email"]).cookie)
        assert status == 200
        assert "wiki-menu" in offered(body.decode())
