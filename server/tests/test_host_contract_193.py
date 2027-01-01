from __future__ import annotations

import inspect
import io
import tomllib
import unittest
import warnings
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

import realminute
from realminute import web
from realminute.recording import config as recording_config


_EXPECTED_POST_ROUTES = {
    "/api/meetings/caption-input/open": ("_handle_caption_open", False),
    "/api/meetings/caption-input/frame": ("_handle_caption_frame", True),
    "/api/meetings/caption-input/close": ("_handle_caption_close", False),
    "/api/meetings/captions/snapshot": ("_handle_caption_snapshot", False),
    "/api/meetings/captions/translation": ("_handle_caption_translation", False),
    "/api/meetings/start": ("_handle_meet_start", False),
    "/api/meetings/chunk": ("_handle_meet_chunk", True),
    "/api/meetings/authoring-choices": ("_handle_meet_save_choices", False),
    "/api/meetings/reference-consent": ("_handle_meet_reference_consent", False),
    "/api/meetings/stop": ("_handle_meet_stop", False),
    "/api/meetings/hand": ("_handle_meet_hand", False),
    "/api/meetings/stop-stalled": ("_handle_meet_stop_stalled", False),
    "/api/meetings/finalize-received": ("_handle_meet_finalize_received", False),
    "/api/meetings/recovery/analyze": ("_handle_meet_device_recovery_analyze", True),
    "/api/meetings/recovery/apply": ("_handle_meet_device_recovery_apply", False),
    "/api/meetings/relay-seen": ("_handle_meet_relay_seen", False),
    "/api/meetings/pause": ("_handle_meet_pause", False),
    "/api/meetings/transcribe": ("_handle_meet_transcribe", False),
    "/api/meetings/trim": ("_handle_meet_trim", False),
    "/api/meetings/trim/suggest": ("_handle_meet_trim_suggest", False),
    "/api/meetings/upload": ("_handle_meet_upload", True),
    "/api/meetings/attachment": ("_handle_meet_attachment", True),
    "/api/meetings/photo": ("_handle_meet_photo_upload", True),
    "/api/meetings/photo/delete": ("_handle_meet_photo_delete", False),
    "/api/meetings/answer": ("_handle_meet_answer", False),
    "/api/meetings/questions/dismiss": ("_handle_meet_questions_dismiss", False),
    "/api/meetings/revise": ("_handle_meet_revise", False),
    "/api/meetings/cancel": ("_handle_meet_cancel", False),
    "/api/meetings/memo": ("_handle_meet_memo", False),
    "/api/meetings/hwpx/render": ("_handle_meet_hwpx_render", False),
    "/api/meetings/wiki/request": ("_handle_meet_wiki_request", False),
    "/api/meetings/wiki/approve": ("_handle_meet_wiki_approve", False),
    "/api/meetings/wiki/resume": ("_handle_meet_wiki_resume", False),
    "/api/meetings/wiki/withdraw": ("_handle_meet_wiki_withdraw", False),
    "/api/meetings/review/resume": ("_handle_meet_review_resume", False),
    "/api/meetings/minutes/edit": ("_handle_meet_minutes_edit", False),
    "/api/meetings/minutes/share-brief": ("_handle_meet_minutes_share_brief_save", False),
    "/api/meetings/minutes/restore-shared": ("_handle_meet_minutes_restore_shared", False),
    "/api/meetings/info/undo": ("_handle_meet_info_undo", False),
    "/api/meetings/minutes/confirm": ("_handle_meet_minutes_confirm", False),
    "/api/meetings/minutes/preview": ("_handle_meet_minutes_preview", False),
    "/api/meetings/delete": ("_handle_meet_delete", False),
    "/api/meetings/restore": ("_handle_meet_restore", False),
    "/api/meetings/discard": ("_handle_meet_discard", False),
}
_EXPECTED_DELETE_ROUTES = {
    "/api/meetings/attachment": ("_handle_meet_attachment_delete", False),
}
_EXPECTED_BACKEND_GET_ROUTES = (
    "/api/meetings/ws",
    "/api/meetings/sessions",
    "/api/meetings/facets",
    "/api/meetings/session",
    "/api/meetings/job",
    "/api/meetings/minutes",
    "/api/meetings/minutes/download",
    "/api/meetings/minutes/brief",
    "/api/meetings/minutes/share-brief",
    "/api/meetings/minutes/review-changes",
    "/api/meetings/minutes/versions",
    "/api/meetings/minutes/trace",
    "/api/meetings/hwpx/status",
    "/api/meetings/photos",
    "/api/meetings/photo",
    "/api/meetings/hwpx/download",
    "/api/meetings/wiki/status",
    "/api/meetings/recovery/status",
    "/api/meetings/recovery/audio",
    "/api/meetings/inputs",
    "/api/meetings/pending",
    "/api/meetings/transcript",
    "/api/meetings/transcript/segments",
    "/api/meetings/transcript/download",
    "/api/meetings/compare",
    "/api/meetings/audio",
    "/api/meetings/minutes/html",
    "/api/meetings/chat",
)


class HostContractTest(unittest.TestCase):
    def test_configure_signature(self) -> None:
        params = inspect.signature(web.configure).parameters
        self.assertEqual(
            list(params),
            ["repo_root", "publisher", "auto_publish", "photos",
             "markdown_render", "security", "backend_factory",
             "host_init", "list_projects", "identity", "ingest"],
        )
        for param in params.values():
            self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(
            params["ingest"].default, None,
            "configure(ingest=...) must stay optional",
        )

    def test_configure_ingest_alias_warns_and_sets_publisher(self) -> None:
        sentinel = object()
        saved = web._PUBLISHER
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                web.configure(ingest=sentinel)
            self.assertTrue(
                any(issubclass(w.category, DeprecationWarning) and "ingest" in str(w.message)
                    for w in caught),
                "configure(ingest=...) must emit a DeprecationWarning",
            )
            self.assertIs(web._PUBLISHER, sentinel)
        finally:
            web._PUBLISHER = saved

    def test_configure_publisher_needs_no_warning(self) -> None:
        sentinel = object()
        saved = web._PUBLISHER
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                web.configure(publisher=sentinel)
            self.assertFalse(
                [w for w in caught if issubclass(w.category, DeprecationWarning)],
                "configure(publisher=...) must not warn",
            )
            self.assertIs(web._PUBLISHER, sentinel)
        finally:
            web._PUBLISHER = saved

    def test_configure_ingest_falls_back_only(self) -> None:
        preferred = object()
        saved = web._PUBLISHER
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                web.configure(publisher=preferred, ingest=object())
            self.assertIs(web._PUBLISHER, preferred)
        finally:
            web._PUBLISHER = saved

    def test_mixin_routes_resolve(self) -> None:
        self.assertEqual(dict(web._MEET_POST_ROUTES), _EXPECTED_POST_ROUTES)
        self.assertEqual(dict(web._MEET_DELETE_ROUTES), _EXPECTED_DELETE_ROUTES)
        for path, (method_name, _takes_query) in _EXPECTED_POST_ROUTES.items():
            self.assertTrue(
                callable(getattr(web.MeetingsHandlerMixin, method_name, None)),
                f"{path} routes to missing {method_name}",
            )
        for path, (method_name, _takes_query) in _EXPECTED_DELETE_ROUTES.items():
            self.assertTrue(
                callable(getattr(web.MeetingsHandlerMixin, method_name, None)),
                f"{path} routes to missing {method_name}",
            )
        for name in ("_route_meetings_get", "_route_meetings_post", "_route_meetings_delete"):
            self.assertTrue(callable(getattr(web.MeetingsHandlerMixin, name, None)), name)

    def test_recording_host_hooks(self) -> None:
        params = inspect.signature(recording_config.set_host_paths).parameters
        self.assertEqual(list(params), ["canonical_layer_root", "recordings_root"])
        for param in params.values():
            self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIsNone(param.default)
        exporter_params = inspect.signature(recording_config.set_trace_exporter).parameters
        self.assertEqual(list(exporter_params), ["exporter"])
        self.assertEqual(
            exporter_params["exporter"].kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        self.assertIs(
            exporter_params["exporter"].default, inspect.Parameter.empty,
            "set_trace_exporter(exporter) must keep exporter required",
        )
        hook_params = inspect.signature(recording_config.add_server_start_hook).parameters
        self.assertEqual(list(hook_params), ["hook"])
        self.assertEqual(
            hook_params["hook"].kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        self.assertIs(
            hook_params["hook"].default, inspect.Parameter.empty,
            "add_server_start_hook(hook) must keep hook required",
        )
        import realminute.recording as recording

        for name in ("set_host_paths", "set_trace_exporter", "add_server_start_hook"):
            self.assertTrue(callable(getattr(recording, name, None)), name)
            self.assertIs(
                getattr(recording, name), getattr(recording_config, name), name)

    def test_version_bumped_and_changelog(self) -> None:
        self.assertNotEqual(realminute.__version__, "0.1.0",
                            "host-contract change must bump the version")
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with open(pyproject, "rb") as fh:
            version = tomllib.load(fh)["project"]["version"]
        self.assertEqual(version, realminute.__version__)
        changelog = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
        self.assertTrue(changelog.is_file(), "host-facing CHANGELOG.md is required")
        text = changelog.read_text(encoding="utf-8")
        self.assertIn("ingest", text)
        self.assertIn(version, text)


class HostGetContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.host = web.MeetingsHandlerMixin()
        self.host.command = "GET"
        self.host.headers = {}
        self.host._write_json = mock.Mock()
        self.backend = mock.Mock()
        self.enterContext(mock.patch.object(web, "_ensure_host"))
        self.get_backend = self.enterContext(mock.patch.object(
            web, "_meetings_backend", return_value=self.backend))

    def get(self, url: str) -> bool:
        parsed = urlparse(url)
        params = parse_qs(parsed.query, keep_blank_values=True)
        return self.host._route_meetings_get(parsed.path, params, parsed)

    def test_get_backend_routes_report_storage_unavailable(self) -> None:
        self.get_backend.side_effect = RuntimeError("synthetic backend unavailable")
        for path in _EXPECTED_BACKEND_GET_ROUTES:
            with self.subTest(path=path):
                self.host._write_json.reset_mock()
                self.get_backend.reset_mock()
                self.assertTrue(self.get(path))
                self.get_backend.assert_called_once_with()
                self.host._write_json.assert_called_once_with(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False,
                     "error": "회의록 저장 공간을 찾을 수 없습니다: 서버 내부 오류"},
                )

    def test_get_unknown_routes_fall_through_without_a_response(self) -> None:
        for path in ("/meetings", "/api/meetings", "/api/meetings/unknown",
                     "/api/meetings/ws/extra", "/api/meetings/sessions/extra",
                     "/api/meetings/hwpx/status/extra"):
            with self.subTest(path=path):
                self.assertFalse(self.get(path))
                self.host._write_json.assert_not_called()
                self.get_backend.assert_not_called()

    def test_get_ws_dispatches_a_valid_upgrade(self) -> None:
        self.host.headers = {
            "Upgrade": "websocket", "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        }
        self.host.rfile = io.BytesIO()
        self.host.wfile = io.BytesIO()
        with mock.patch.object(web, "_wire_live") as wire_live, \
                mock.patch.object(web, "_IDENTITY", None), \
                mock.patch.object(web.live.HUB, "serve") as serve:
            self.assertTrue(self.get("/api/meetings/ws"))
        wire_live.assert_called_once_with(self.backend)
        serve.assert_called_once_with(self.host.rfile, self.host.wfile, {}, None)
        self.assertTrue(self.host.close_connection)
        self.assertEqual(self.host.wfile.getvalue(), (
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
        ))
        self.host._write_json.assert_not_called()

    def test_get_ws_rejects_a_plain_request(self) -> None:
        self.assertTrue(self.get("/api/meetings/ws"))
        self.host._write_json.assert_called_once_with(
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "error": "WebSocket 연결 요청이 아닙니다."},
        )

    def test_get_live_returns_counts_and_presence(self) -> None:
        with mock.patch.object(web.live.HUB, "counts", return_value={
            "screens": 2, "editing": 1,
        }) as counts, mock.patch.object(web.live.HUB, "presence", return_value=[]) as presence:
            self.assertTrue(self.get("/api/meetings/live"))
        counts.assert_called_once_with()
        presence.assert_called_once_with()
        self.host._write_json.assert_called_once_with(
            HTTPStatus.OK, {"ok": True, "screens": 2, "editing": 1, "presence": []})
        self.get_backend.assert_not_called()

    def test_get_intake_key_reports_disabled_without_host_settings(self) -> None:
        with mock.patch("realminute.intake.intake_config", return_value={
            "url": "", "key_secret": "",
        }), mock.patch.object(web, "_IDENTITY", None):
            self.assertTrue(self.get("/api/meetings/intake-key"))
        self.host._write_json.assert_called_once_with(
            HTTPStatus.OK, {"ok": True, "enabled": False})
        self.get_backend.assert_not_called()

    def test_get_projects_uses_the_host_provider(self) -> None:
        projects = [{"id": "demo", "label": "Synthetic project"}]
        with mock.patch.object(web, "_LIST_PROJECTS", mock.Mock(return_value=projects)) as provider:
            self.assertTrue(self.get("/api/meetings/projects"))
        provider.assert_called_once_with()
        self.host._write_json.assert_called_once_with(
            HTTPStatus.OK, {"ok": True, "projects": projects})
        self.get_backend.assert_not_called()

    def test_get_profile_options_uses_the_job_provider(self) -> None:
        options = {"audiences": [{"id": "internal", "label": "Synthetic profile"}]}
        with mock.patch("realminute.job.profile_options", return_value=options) as provider:
            self.assertTrue(self.get("/api/meetings/profile-options"))
        provider.assert_called_once_with()
        self.host._write_json.assert_called_once_with(HTTPStatus.OK, options)
        self.get_backend.assert_not_called()

    def test_get_sessions_returns_the_legacy_list(self) -> None:
        self.backend.session_manager.list_sessions.return_value = [{
            "session_id": "demo-session", "title": "Synthetic meeting", "chunk_index": {},
        }]
        with mock.patch.object(self.host, "_meet_active_queue", return_value=None) as queue:
            self.assertTrue(self.get("/api/meetings/sessions"))
        self.backend.session_manager.list_sessions.assert_called_once_with()
        self.backend.session_manager.search_sessions.assert_not_called()
        queue.assert_called_once_with(self.backend, "demo-session")
        self.host._write_json.assert_called_once_with(HTTPStatus.OK, {
            "ok": True,
            "sessions": [{"session_id": "demo-session", "title": "Synthetic meeting", "queue": None}],
        })

    def test_get_sessions_passes_search_parameters_and_returns_pagination(self) -> None:
        self.backend.session_manager.search_sessions.return_value = ([{
            "session_id": "demo-session", "chunk_index": {},
        }], 5)
        self.backend.session_manager.get_session.return_value = None
        self.assertTrue(self.get("/api/meetings/sessions?q=Synthetic&limit=2&offset=1&sort=date_asc"))
        self.backend.session_manager.search_sessions.assert_called_once_with(
            query="Synthetic", status=None, since=None, limit=2, offset=1,
            kind=None, project=None, participant=None, sort="date_asc",
        )
        self.backend.session_manager.list_sessions.assert_not_called()
        self.host._write_json.assert_called_once_with(HTTPStatus.OK, {
            "ok": True, "sessions": [{"session_id": "demo-session"}],
            "total": 5, "limit": 2, "offset": 1, "has_more": True,
        })

    def test_get_hwpx_status_returns_template_entries_for_each_variant(self) -> None:
        session = SimpleNamespace(session_id="demo-session", handed_to={})
        self.backend.session_manager.get_session.return_value = session
        templates = ("meeting_public_kr_v3", "meeting_agenda_kr_v1", "internal_report_kr_v1")
        entry = {"exists": False, "size": 0, "mtime": None,
                 "verified": False, "plan_status": None}
        for query, variant in (("", "main"), ("&variant=external", "external")):
            with self.subTest(variant=variant):
                self.host._write_json.reset_mock()
                self.backend.session_manager.get_session.reset_mock()
                self.host._meet_minutes_target = mock.Mock(return_value=(2, Path("synthetic-minutes.md")))
                self.host._meet_hwpx_targets = mock.Mock(return_value={})
                self.host._meet_hwpx_entry = mock.Mock(side_effect=lambda _targets: dict(entry))
                self.assertTrue(self.get(
                    "/api/meetings/hwpx/status?session_id=demo-session&version=v2" + query))
                self.backend.session_manager.get_session.assert_called_once_with("demo-session")
                self.host._meet_minutes_target.assert_called_once_with(self.backend, session, "v2")
                self.assertEqual(self.host._meet_hwpx_targets.call_args_list, [
                    mock.call(self.backend, session, 2, template, variant) for template in templates
                ])
                self.assertEqual(self.host._meet_hwpx_entry.call_args_list, [mock.call({})] * 3)
                self.host._write_json.assert_called_once_with(HTTPStatus.OK, {
                    "ok": True, "session_id": "demo-session", "version": 2, "variant": variant,
                    "renders": [dict(entry, template=template, variant=variant) for template in templates],
                })

    def test_get_hwpx_status_rejects_invalid_versions(self) -> None:
        self.backend.session_manager.get_session.return_value = SimpleNamespace(
            session_id="demo-session", session_dir=Path("synthetic-session"), handed_to={})
        for version in ("-1", "999999999999999999999999999999"):
            with self.subTest(version=version):
                self.host._write_json.reset_mock()
                self.assertTrue(self.get(
                    "/api/meetings/hwpx/status?session_id=demo-session&version=" + version))
                self.host._write_json.assert_called_once_with(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": "판본 번호가 올바르지 않습니다."})


if __name__ == "__main__":
    unittest.main()
