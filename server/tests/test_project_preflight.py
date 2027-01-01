from types import SimpleNamespace
from realminute import web


def test_selected_project_named_general_meeting_keeps_its_opaque_identity():
    session = SimpleNamespace(session_id="demo-preflight", meeting_date="2026-01-01",
                              project="일반 회의", project_id="opaque-selected",
                              display_title=lambda: "Synthetic meeting")
    handler = web.MeetingsHandlerMixin()
    for body in ({}, {"confirmed": True}, {"confirmed": True, "project": "일반 회의", "project_id": "opaque-selected"}):
        response, preview, date, label, pid = handler._meet_publish_preflight(session, 1, body)
        assert response is None
        assert pid == "opaque-selected" and label == "일반 회의"
    response, _, _, _, pid = handler._meet_publish_preflight(session, 1,
        {"confirmed": True, "project": "일반 회의", "project_id": ""})
    assert response is None and pid == ""
