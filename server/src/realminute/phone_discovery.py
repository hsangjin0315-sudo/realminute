"""Advertises the phone listener as _realminute._tcp so a paired phone finds a PC that moved.

The advertisement is only a hint: the phone verifies the PC's identity key before
it trusts an address. Nothing in it names the user or the computer.
"""

import hashlib
import ipaddress
import socket
import struct
import threading
import time

SERVICE = "_realminute._tcp.local."
GROUP = "224.0.0.251"
PORT = 5353
TTL_SECONDS = 120
_PTR, _TXT, _A, _SRV = 12, 16, 1, 33
_IN, _IN_FLUSH = 1, 0x8001


def discovery_tag(pc_id: str) -> str:
    return hashlib.sha256(pc_id.encode("utf-8")).hexdigest()[:16]


def _encode_name(name: str) -> bytes:
    return b"".join(bytes([len(part)]) + part.encode("ascii") for part in name.rstrip(".").split(".")) + b"\0"


def _names(tag: str):
    return f"rm-{tag}.{SERVICE}", f"rm-{tag}.local."


def announcement(tag: str, ip: str, port: int, ttl: int = TTL_SECONDS) -> bytes:
    instance, host = _names(tag)
    text = b"".join(bytes([len(item)]) + item for item in (b"v=2", f"id={tag}".encode("ascii")))
    records = (
        (SERVICE, _PTR, _IN, _encode_name(instance)),
        (instance, _SRV, _IN_FLUSH, struct.pack(">HHH", 0, 0, port) + _encode_name(host)),
        (instance, _TXT, _IN_FLUSH, text),
        (host, _A, _IN_FLUSH, ipaddress.IPv4Address(ip).packed),
    )
    packet = struct.pack(">6H", 0, 0x8400, 0, len(records), 0, 0)
    for name, kind, group, data in records:
        packet += _encode_name(name) + struct.pack(">HHIH", kind, group, ttl, len(data)) + data
    return packet


def question_names(packet: bytes) -> list:
    """Names asked for by an mDNS query; empty for responses and malformed packets."""
    try:
        _, flags, count = struct.unpack_from(">3H", packet)
        if flags & 0x8000:
            return []
        names, offset = [], 12
        for _ in range(min(count, 32)):
            labels, cursor, after, jumps = [], offset, None, 0
            while packet[cursor]:
                if packet[cursor] >= 0xC0:
                    after = after or cursor + 2
                    cursor = struct.unpack_from(">H", packet, cursor)[0] & 0x3FFF
                    jumps += 1
                    if jumps > 8:
                        return []
                    continue
                end = cursor + 1 + packet[cursor]
                labels.append(packet[cursor + 1:end].decode("utf-8", "replace"))
                cursor = end
            names.append(".".join(labels).lower() + ".")
            offset = (after or cursor + 1) + 4
        return names
    except (IndexError, struct.error):
        return []


class Advertisement:
    def __init__(self, tag: str, ip: str, port: int, network):
        self._live = announcement(tag, ip, port)
        self._gone = announcement(tag, ip, port, ttl=0)
        self._asked = {SERVICE, *_names(tag)}
        self._network = network
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", PORT))
            local = socket.inet_aton(ip)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + local)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, local)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.settimeout(0.2)
        except BaseException:
            sock.close()
            raise
        self._socket = sock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _send(self, packet: bytes) -> None:
        try:
            self._socket.sendto(packet, (GROUP, PORT))
        except OSError:
            pass

    def _serve(self) -> None:
        started = sent = time.monotonic()
        self._send(self._live)
        repeat = True
        while not self._stop.is_set():
            if repeat and time.monotonic() - started >= 1:
                repeat, sent = False, time.monotonic()
                self._send(self._live)
            try:
                packet, peer = self._socket.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                self._stop.wait(1)
                continue
            if (ipaddress.ip_address(peer[0]) in self._network and time.monotonic() - sent >= 1
                    and self._asked.intersection(question_names(packet))):
                sent = time.monotonic()
                self._send(self._live)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._send(self._gone)
        self._socket.close()
