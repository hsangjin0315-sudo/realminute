import http.client
from functools import partial
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import test_onboarding
from realminute import solo
from scripts.local_server import LoopbackServer


def test_the_entry_point_reads_no_meeting_setting_before_it_has_cleaned_the_environment():
    loaded = subprocess.run(
        [sys.executable, "-B", "-c", "import sys, scripts.local_server\n"
         "print([m for m in ('realminute.job', 'realminute.recording.config') if m in sys.modules])"],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, check=True)
    assert loaded.stdout.strip() == "[]"


def test_a_silent_phone_is_dropped_after_a_minute_and_the_pc_window_is_not():
    listeners, timeouts = [], {}

    class Recorded(LoopbackServer):
        def __init__(self, *args):
            super().__init__(*args)
            listeners.append(self)

    handle = solo.SoloHandler.handle

    def recorded(handler):
        timeouts[handler.server.server_port] = handler.connection.gettimeout()
        return handle(handler)

    plain = SimpleNamespace(wrap_socket=lambda sock, **_: sock)
    with_phone = partial(test_onboarding.serve, device_endpoint=("127.0.0.1", 0, "localhost", plain))

    def check(data, origin, port, secret):
        phone = next(server for server in listeners if server.server_port != port)
        for target in (port, phone.server_port):
            conn = http.client.HTTPConnection("127.0.0.1", target, timeout=10)
            try:
                conn.request("GET", "/")
                conn.getresponse().read()
            finally:
                conn.close()
        assert timeouts == {port: None, phone.server_port: 60}

    with patch("scripts.local_server.LoopbackServer", Recorded), patch.object(solo.SoloHandler, "handle", recorded), \
            patch.object(test_onboarding, "serve", with_phone):
        test_onboarding.TestLocalServerOnboardingAPI()._run_with_server(check)
