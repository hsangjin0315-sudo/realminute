from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import socket
import struct
import tempfile
import time
import unittest
from unittest import mock

from realminute import phone_tls
from realminute.personal_devices import PersonalDevices
from realminute.phone_discovery import SERVICE, announcement, discovery_tag, question_names


class Server(ThreadingHTTPServer):
    allow_reuse_address = False


class ListenerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = folder.name
        self.net = ipaddress.IPv4Interface("127.0.0.1/8")
        patcher = mock.patch.object(phone_tls, "interfaces", lambda: [])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(phone_tls, "select", lambda rows: self.net)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.advertised = []

    def open_app(self, **options):
        devices = PersonalDevices(self.data, backend=None)
        devices.set_listener_enabled(True)
        devices.attach_listener(phone_tls.Listener(Server, BaseHTTPRequestHandler, **options))

        def advertise(net, port):
            self.advertised.append((str(net), port))
            return mock.Mock()

        devices.listener.advertise = advertise
        self.addCleanup(devices.close)
        devices.listener.start()
        return devices

    def test_port_survives_a_restart(self):
        first = self.open_app()
        port = first.listener.http.server_port
        first.close()
        self.assertEqual(port, self.open_app().listener.http.server_port)

    def test_a_taken_port_is_replaced_and_the_replacement_is_kept(self):
        first = self.open_app()
        port = first.listener.http.server_port
        first.close()
        with socket.socket() as squatter:
            squatter.bind(("127.0.0.1", port))
            squatter.listen()
            second = self.open_app()
            moved = second.listener.http.server_port
            self.assertNotEqual(port, moved)
            second.close()
        self.assertEqual(moved, self.open_app().listener.http.server_port)

    def test_a_running_listener_follows_a_changed_address_and_advertises_it(self):
        devices = self.open_app(watch_seconds=0.05)
        port = devices.listener.http.server_port
        first_pin = devices.listener.pin
        self.net = ipaddress.IPv4Interface("127.0.0.1/16")
        deadline = time.monotonic() + 5
        while len(self.advertised) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual([("127.0.0.1/8", port), ("127.0.0.1/16", port)], self.advertised)
        self.assertNotEqual(first_pin, devices.listener.pin)


class AdvertisementTests(unittest.TestCase):
    def test_carries_a_tag_and_no_identifier_or_computer_name(self):
        pc_id = "0123456789abcdef0123456789abcdef"
        packet = announcement(discovery_tag(pc_id), "192.168.10.5", 8443)
        self.assertIn(f"id={discovery_tag(pc_id)}".encode(), packet)
        self.assertNotIn(pc_id.encode(), packet)
        self.assertNotIn(socket.gethostname().split(".")[0].encode(), packet)

    def test_reads_query_names_and_ignores_responses_and_loops(self):
        name = b"".join(bytes([len(part)]) + part.encode() for part in SERVICE.rstrip(".").split(".")) + b"\0"
        query = struct.pack(">6H", 0, 0, 2, 0, 0, 0) + name + struct.pack(">HH", 12, 1) + b"\xc0\x0c\0\x0c\0\x01"
        self.assertEqual([SERVICE, SERVICE], question_names(query))
        self.assertEqual([], question_names(announcement("a" * 16, "192.168.10.5", 1)))
        self.assertEqual([], question_names(struct.pack(">6H", 0, 0, 1, 0, 0, 0) + b"\xc0\x0c"))
        self.assertEqual([], question_names(b"\0"))


if __name__ == "__main__":
    unittest.main()
