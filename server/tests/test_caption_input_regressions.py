from __future__ import annotations

import socket
import struct
import threading
import time
from unittest.mock import patch

import pytest

from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.recording import SessionManager
import test_caption_input as helpers

OWNER, RATE = helpers.OWNER, helpers.RATE


@pytest.fixture
def recording(tmp_path):
    manager = SessionManager(tmp_path)
    session = manager.create_session(title="Synthetic boundary", owner=OWNER)
    receiver = CaptionInputReceiver()
    accepted, opened = receiver.open(session, OWNER, RATE)
    assert accepted
    return manager, session, receiver, opened["run"]


@pytest.mark.parametrize("transition", ["stop", "delete", "owner", "revision"])
def test_transition_before_measurement_refuses_frame(recording, transition):
    manager, session, receiver, token = recording
    unpack = struct.unpack

    def transition_after_decode(fmt, body):
        values = unpack(fmt, body)
        if transition == "stop":
            session.stop()
        elif transition == "delete":
            manager.delete_session(session.session_id)
        elif transition == "owner":
            session.owner = "other@example.com"
        else:
            session.note_revision = "new-incarnation"
        return values

    with patch("realminute.caption_input.struct.unpack", side_effect=transition_after_decode):
        accepted, _ = receiver.accept(session, OWNER, token, 0, 0, RATE, b"\x01\x00" * 12)
    assert accepted is False
    assert receiver.measure(token)["frames"] == 0
    assert session.chunk_index == {}


def test_initial_audio_gap_then_fresh_audio(recording):
    _, session, receiver, token = recording
    accepted, first = receiver.accept(session, OWNER, token, 1, 12000, RATE, b"\x01\x00" * 12)
    assert accepted
    assert first["gap"] is True
    assert first["skipped_samples"] == 12000
    accepted, second = receiver.accept(session, OWNER, token, 2, 12012, RATE, b"\x02\x00" * 12)
    assert accepted
    assert second["gap"] is False
    assert second["total_samples"] == 24


@pytest.fixture
def http_host():
    helpers.HttpTest.setUpClass()
    test = helpers.HttpTest("test_open_frame_close_flow")
    test.setUp()
    try:
        yield test
    finally:
        test.tearDown()
        helpers.HttpTest.tearDownClass()


def test_oversized_decimal_is_client_error(http_host):
    session = http_host.make_session()
    _, opened = http_host.open_run(session)
    status, _ = http_host.send_frame(session, opened["run"], "9" * 5000, 0)
    assert status == 400


def test_shutdown_refuses_admission_and_frames(http_host):
    session = http_host.make_session()
    _, opened = http_host.open_run(session)
    http_host.backend.shutdown()
    status, _ = http_host.open_run(session)
    assert status == 503
    status, _ = http_host.send_frame(session, opened["run"], 0, 0)
    assert status == 503


def test_shutdown_between_admission_and_open(http_host):
    session = http_host.make_session()
    receiver = http_host.backend.caption_input
    original_open = receiver.open

    def shutdown_before_open(*args):
        http_host.backend.shutdown()
        return original_open(*args)

    with patch.object(receiver, "open", side_effect=shutdown_before_open):
        status, _ = http_host.open_run(session)
    assert status in (409, 503)


@pytest.mark.parametrize("route", ["open", "frame", "close"])
def test_caption_body_read_has_deadline(http_host, monkeypatch, route):
    monkeypatch.setattr(web, "_CAPTION_BODY_TIMEOUT", 0.08, raising=False)
    session = http_host.make_session()
    _, opened = http_host.open_run(session)
    target = f"/api/meetings/caption-input/{route}"
    if route == "frame":
        target += (f"?session_id={session.session_id}&run={opened['run']}"
                   f"&seq=0&sample_offset=0&sample_rate={RATE}")
    conn = socket.create_connection(("127.0.0.1", http_host.server.server_address[1]), timeout=1.5)
    try:
        conn.sendall((f"POST {target} HTTP/1.0\r\nHost: localhost\r\n"
                      "X-Requested-With: XMLHttpRequest\r\nContent-Type: application/json\r\n"
                      "Content-Length: 100\r\n\r\n{").encode())
        response = conn.recv(4096)
        assert b"408" in response.split(b"\r\n", 1)[0]
    finally:
        conn.close()


def test_caption_body_trickle_has_total_deadline(http_host, monkeypatch):
    monkeypatch.setattr(web, "_CAPTION_BODY_TIMEOUT", 0.15)
    conn = socket.create_connection(("127.0.0.1", http_host.server.server_address[1]), timeout=1.5)

    def trickle():
        for byte in b"ull":
            time.sleep(0.1)
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                return

    conn.sendall(b"POST /api/meetings/caption-input/open HTTP/1.0\r\nHost: localhost\r\n"
                 b"X-Requested-With: XMLHttpRequest\r\nContent-Type: application/json\r\n"
                 b"Content-Length: 4\r\n\r\nn")
    thread = threading.Thread(target=trickle)
    thread.start()
    try:
        response = conn.recv(4096)
        assert b"408" in response.split(b"\r\n", 1)[0]
    finally:
        conn.close()
        thread.join(timeout=1)
    assert not thread.is_alive()
