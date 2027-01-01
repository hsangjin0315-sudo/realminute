from types import SimpleNamespace

import pytest

from realminute.browser_origin import browser_origin_allowed


@pytest.mark.parametrize(("headers", "allowed"), [
    ({"Host": "tenant.example", "Origin": "https://tenant.example", "X-Forwarded-Proto": "https"}, True),
    ({"Host": "another.example:443", "Origin": "https://another.example", "X-Forwarded-Proto": "https"}, True),
    ({"Host": "[::1]:9000", "Origin": "http://[::1]:9000"}, True),
    ({"Host": "local.example:80", "Origin": "http://local.example"}, True),
    ({"Host": "local.example"}, True),
    ({"Host": "tenant.example", "Origin": "https://other.example", "X-Forwarded-Proto": "https"}, False),
    ({"Host": "tenant.example", "Origin": "http://tenant.example", "X-Forwarded-Proto": "https"}, False),
    ({"Host": "local.example:9000", "Origin": "http://local.example:9001"}, False),
    ({"Host": "local.example", "Origin": "null"}, False),
    ({"Host": "local.example", "Sec-Fetch-Site": "cross-site"}, False),
])
def test_browser_origin_policy(headers, allowed):
    assert browser_origin_allowed(SimpleNamespace(headers=headers)) is allowed


def test_live_channel_checks_origin_before_opening_meeting_data():
    from unittest.mock import Mock

    from realminute.web import MeetingsHandlerMixin

    handler = MeetingsHandlerMixin()
    handler.headers = {"Host": "tenant.example", "Origin": "null"}
    handler._write_json = Mock()
    handler._meet_backend_or_503 = Mock()
    handler._meet_live_socket()
    assert handler._write_json.call_args.args[0] == 403
    handler._meet_backend_or_503.assert_not_called()
