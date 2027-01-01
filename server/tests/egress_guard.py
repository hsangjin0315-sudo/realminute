"""Records every outbound call a flow makes and refuses the ones the test did not allow.

`allow_host` answers `urlopen` calls for one host with a synthetic reply; `allow_program` lets a child
program start. Anything else — another host, a direct socket or name lookup off this machine, another
program — is listed in `blocked` and fails with `OSError`, so no test reaches a real service.
Product code may swallow that error, so tests assert `blocked` themselves (the fixture does at the end).

A child program's own traffic is not seen, only that it started. C extensions that open sockets
without Python (libpq) are not seen either; fake them at their adapter.
"""
from __future__ import annotations

import io
import ipaddress
import os
import sys
import urllib.request
from contextlib import contextmanager
from email.message import Message
from unittest.mock import patch
from urllib.parse import urlsplit

_active: "Egress | None" = None


class EgressBlocked(OSError):
    pass


def _local(host) -> bool:
    host = host.decode() if isinstance(host, bytes) else host
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class Reply(io.BytesIO):
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        super().__init__(body)
        self.status = 200
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value


class Egress:
    def __init__(self):
        self.sent: list[str] = []
        self.blocked: list[str] = []
        self._hosts = {}
        self._programs: dict[str, str | None] = {}

    def allow_host(self, host: str, respond) -> None:
        """`respond(request)` returns `(label, Reply)`; the label is what `sent` lists."""
        self._hosts[host] = respond

    def allow_program(self, name: str, label: str | None = None) -> None:
        """A labelled program is a destination and shows in `sent`; an unlabelled one is a local tool."""
        self._programs[name] = label

    def take(self) -> list[str]:
        sent, self.sent = self.sent, []
        return sent

    def refuse(self, what: str):
        self.blocked.append(what)
        raise EgressBlocked(f"test egress guard refused {what}")

    def _open(self, opener, request, data=None, timeout=None):
        if isinstance(request, str):
            request = urllib.request.Request(request, data)
        url = urlsplit(request.full_url)
        respond = self._hosts.get(url.hostname)
        if respond is None:
            self.refuse(f"url:{url.hostname}")
        label, reply = respond(request)
        self.sent.append(label)
        return reply

    def _audit(self, event: str, args: tuple) -> None:
        if event == "subprocess.Popen":
            name = os.path.basename(os.fsdecode(args[0]))
            if name not in self._programs:
                self.refuse(f"program:{name}")
            if self._programs[name]:
                self.sent.append(self._programs[name])
        elif event == "os.system":
            self.refuse("os.system")
        elif event in ("socket.connect", "socket.sendto"):
            address = args[1]
            if isinstance(address, tuple) and not _local(address[0]):
                self.refuse(f"socket:{address[0]}:{address[1]}")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname") and not _local(args[0]):
            self.refuse(f"lookup:{args[0]}")


def _hook(event: str, args: tuple) -> None:
    if _active is not None and event.startswith(("subprocess.", "os.system", "socket.")):
        _active._audit(event, args)


sys.addaudithook(_hook)


@contextmanager
def guarded():
    global _active
    egress = Egress()

    def opened(opener, request, data=None, timeout=None):
        return egress._open(opener, request, data, timeout)

    previous, _active = _active, egress
    try:
        with patch.object(urllib.request.OpenerDirector, "open", opened):
            yield egress
    finally:
        _active = previous
