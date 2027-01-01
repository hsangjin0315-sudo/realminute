import ctypes
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import secrets
import ssl
import sys
import tempfile
import threading
import time


LEAF_RENEW_SECONDS = 12 * 3600


def interfaces():
    if os.name != "nt":
        raise OSError()
    from ctypes import wintypes

    class Row(ctypes.Structure):
        _fields_ = [(k, wintypes.DWORD) for k in ("addr", "index", "mask", "broadcast", "size")] + [
            ("unused", wintypes.WORD), ("flags", wintypes.WORD)]
    table = ctypes.WinDLL("iphlpapi.dll", winmode=0x800).GetIpAddrTable
    size = wintypes.DWORD()
    if table(None, ctypes.byref(size), False) != 122:
        raise OSError()
    buf = ctypes.create_string_buffer(size.value)
    if table(buf, ctypes.byref(size), False):
        raise OSError()
    for i in range(int.from_bytes(buf.raw[:4], "little")):
        row = Row.from_buffer(buf, 4 + i * ctypes.sizeof(Row))
        if not row.flags & 0x48:
            yield tuple(str(ipaddress.IPv4Address(x.to_bytes(4, "little"))) for x in (row.addr, row.mask))


def select(rows):
    choices = []
    for addr, mask in rows:
        net = ipaddress.IPv4Interface(f"{addr}/{mask}")
        if not any(net.network.subnet_of(ipaddress.ip_network(r)) for r in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            continue
        if net.ip not in (net.network.network_address, net.network.broadcast_address):
            choices.append(net)
    if len(choices) != 1:
        raise ValueError()
    return choices[0]


def disable_tls_resumption(tls):
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.options |= getattr(ssl, "OP_NO_TICKET", 0)
    tls.options |= getattr(ssl, "OP_NO_COMPRESSION", 0)
    if hasattr(tls, "num_tickets"):
        tls.num_tickets = 0
    return tls


def cert_pin_from_pem(cert_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    data = Path(cert_path).read_bytes()
    cert = x509.load_pem_x509_certificate(data)
    return cert.fingerprint(hashes.SHA256()).hex()


def identity(ip):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "RealMinute")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=2)).not_valid_after(now + timedelta(hours=13))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    tls = disable_tls_resumption(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
    with tempfile.TemporaryDirectory() as folder:
        pem = Path(folder) / "session.pem"
        secret = secrets.token_hex(32).encode()
        pem.write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                          ser.BestAvailableEncryption(secret)) + cert.public_bytes(ser.Encoding.PEM))
        tls.load_cert_chain(pem, password=secret)
    return tls, cert.fingerprint(hashes.SHA256()).hex()


class Listener:
    def __init__(self, factory, handler, *, preferred_port=0, watch_seconds=5):
        self.factory, self.handler = factory, handler
        self.preferred_port = int(preferred_port)
        self.watch_seconds = watch_seconds
        self.advertise = None
        self.on_port = None
        self.http = self.net = self.advertisement = None
        self._lock = threading.RLock()
        self._stop_watching = None

    def _bind(self, ip, port):
        try:
            return self.factory((str(ip), port), self.handler)
        except OSError:
            if port == 0:
                raise
            return self.factory((str(ip), 0), self.handler)

    def start(self):
        with self._lock:
            net = select(interfaces())
            if self.http and net == self.net:
                return
            self._shut()
            self._open(net)
            if self._stop_watching is None:
                self._stop_watching = threading.Event()
                threading.Thread(target=self._watch, args=(self._stop_watching,), daemon=True).start()
        self._report_port()

    def _open(self, net):
        tls, pin = identity(net.ip)
        http = self._bind(net.ip, self.preferred_port)
        try:
            http.verify_request = lambda request, peer: ipaddress.ip_address(peer[0]) in net.network
            http.socket = tls.wrap_socket(http.socket, server_side=True, do_handshake_on_connect=False)
            http.phone_host = f"{net.ip}:{http.server_port}"
            self.thread = threading.Thread(target=http.serve_forever, args=(0.05,), daemon=True)
            self.thread.start()
        except BaseException:
            http.server_close()
            raise
        self.http, self.net, self.pin = http, net, pin
        self.preferred_port = http.server_port
        self.issued = time.monotonic()
        if self.advertise:
            try:
                self.advertisement = self.advertise(net, http.server_port)
            except OSError:
                print("휴대폰이 PC를 찾는 알림을 시작하지 못했습니다. 마지막 주소로는 연결할 수 있습니다.",
                      file=sys.stderr, flush=True)

    def _report_port(self):
        # Called without the listener lock: the callback takes the device store's lock,
        # whose holder may be waiting to close this listener.
        if self.on_port and self.http:
            self.on_port(self.preferred_port)

    def _watch(self, stop):
        while not stop.wait(self.watch_seconds):
            try:
                net = select(interfaces())
                with self._lock:
                    if stop.is_set():
                        return
                    if self.http and net == self.net and time.monotonic() - self.issued < LEAF_RENEW_SECONDS:
                        continue
                    self._shut()
                    self._open(net)
                self._report_port()
            except (OSError, ValueError):
                continue

    def _shut(self):
        if self.advertisement:
            self.advertisement.close()
            self.advertisement = None
        if self.http:
            self.http.shutdown()
            self.http.server_close()
            self.thread.join()
            self.http = self.net = None

    def close(self):
        with self._lock:
            if self._stop_watching:
                self._stop_watching.set()
                self._stop_watching = None
            self._shut()
