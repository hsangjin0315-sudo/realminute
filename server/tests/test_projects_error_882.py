from __future__ import annotations

import unittest
from http import HTTPStatus
from unittest import mock
from urllib.parse import urlparse

from realminute import web


class ProjectListErrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.host = web.MeetingsHandlerMixin()
        self.host.command = "GET"
        self.host.headers = {}
        self.host._write_json = mock.Mock()
        self.enterContext(mock.patch.object(web, "_ensure_host"))

    def get(self, url: str) -> bool:
        parsed = urlparse(url)
        params = {}
        return self.host._route_meetings_get(parsed.path, params, parsed)

    def test_project_list_failure_hides_the_exception_text(self) -> None:
        with mock.patch.object(
            web, "_LIST_PROJECTS", lambda: (_ for _ in ()).throw(RuntimeError("synthetic wiki outage"))
        ):
            self.assertTrue(self.get("/api/meetings/projects"))
        self.host._write_json.assert_called_once_with(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"ok": False, "error": "서버 내부 오류", "error_code": "project-source-unavailable"},
        )

    def test_project_list_failure_without_a_message_still_answers(self) -> None:
        with mock.patch.object(web, "_LIST_PROJECTS", lambda: (_ for _ in ()).throw(RuntimeError())):
            self.assertTrue(self.get("/api/meetings/projects"))
        self.host._write_json.assert_called_once_with(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"ok": False, "error": "서버 내부 오류", "error_code": "project-source-unavailable"},
        )

    def test_project_list_success_is_unchanged(self) -> None:
        with mock.patch.object(
            web, "_LIST_PROJECTS", lambda: [{"id": "demo", "label": "Synthetic project"}]
        ):
            self.assertTrue(self.get("/api/meetings/projects"))
        self.host._write_json.assert_called_once_with(
            HTTPStatus.OK, {"ok": True, "projects": [{"id": "demo", "label": "Synthetic project"}]}
        )


if __name__ == "__main__":
    unittest.main()
