#!/usr/bin/env python3
"""Usage: python3 apps/ios/Tests/run_protocol_check.py [--lan ADDRESS/PREFIX]
(needs cryptography, ffmpeg, ffprobe, whisper-cli, swiftc)

--lan runs the discovery check instead: pass this Mac's Wi-Fi address, such as 192.168.0.2/24.
The PC's listener binds it and advertises on that network while the check runs.
"""
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

IOS = Path(__file__).resolve().parents[1]
ROOT = IOS.parents[1]
HOST = "192.168.10.5"


def write_leaf(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "RealMinute")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=2)).not_valid_after(now + timedelta(hours=12))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    folder.mkdir(exist_ok=True)
    cert_path, key_path = folder / "leaf.pem", folder / "leaf.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


class Relay:
    def __init__(self, work, pc_port, status=None):
        self.seen = b""
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                relay.seen += body
                if status:
                    return self.reply(status, b"{}")
                upstream = http.client.HTTPSConnection(
                    "127.0.0.1", pc_port, timeout=30, context=ssl._create_unverified_context())
                host = f"{HOST}:{pc_port}"
                upstream.request("POST", self.path, body=body, headers={
                    "Host": host, "Origin": f"https://{host}", "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"})
                response = upstream.getresponse()
                data = response.read()
                upstream.close()
                self.reply(response.status, data)

            def reply(self, code, data):
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(*write_leaf(work / "relay"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class PC:
    def __init__(self, work, lan=None):
        self.lan, self.squatter = lan and ipaddress.IPv4Interface(lan), None
        self.work, self.process, self.leaves = work, None, 0
        (work / "dist").mkdir()
        for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
            (work / "dist" / name).write_text("x")
        (work / "model.bin").write_text("x")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]

    def start(self, data="pc"):
        self.stop()
        self.leaves += 1
        cert, key = write_leaf(self.work / f"leaf{self.leaves}")
        secret = secrets.token_hex(32)
        self.log = (self.work / "pc.log").open("a")
        options = ["--data", str(self.work / data), "--desktop", "--port", "0",
                   "--model", str(self.work / "model.bin"), "--dist", str(self.work / "dist")]
        server = str(ROOT / "scripts/local_server.py")
        if self.lan:
            # Interface enumeration is Windows-only; everything else is the shipped listener.
            server_command = [sys.executable, "-c", (
                "import runpy, sys; sys.path.insert(0, sys.argv[1]); from realminute import phone_tls; "
                f"phone_tls.interfaces = lambda: [({str(self.lan.ip)!r}, {str(self.lan.netmask)!r})]; "
                "sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name='__main__')"),
                str(ROOT / "server/src"), server, *options]
        else:
            server_command = [sys.executable, server, *options,
                              "--device-listener", "127.0.0.1", str(self.port), HOST, str(cert), str(key)]
        self.process = subprocess.Popen(
            server_command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.process.stdin.write(secret + "\n")
        self.process.stdin.flush()
        origin = self.process.stdout.readline().strip()
        if not origin:
            raise SystemExit((self.work / "pc.log").read_text())
        self.local = origin.removeprefix("http://")
        launched = self.request("GET", "/launch", headers={"X-App-Start": secret})
        self.cookie = launched.getheader("Set-Cookie").split(";")[0]

    def stop(self):
        if self.process:
            self.process.stdin.close()
            self.process.wait(timeout=30)
            self.process = None
            self.log.close()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(self.local, timeout=30)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        response.data = response.read()
        connection.close()
        return response

    def manage(self, body=None):
        headers = {"Cookie": self.cookie, "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        response = self.request("POST" if body else "GET", "/api/personal-devices",
                                json.dumps(body) if body else None, headers)
        payload = json.loads(response.data)
        if response.status != 200:
            raise RuntimeError(payload)
        return payload

    def command(self, words):
        name = words[0]
        if name == "start":
            self.start(*words[1:])
        elif name == "qr" and self.lan:
            return self.manage({"action": "qr"})["qr"]
        elif name == "qr":
            issued = self.manage({"action": "pair"})
            pin = self.manage()["pc_pin"]
            return f"RM2|{HOST}|{self.port}|{pin}|{issued['code']}|{issued['expires']}"
        elif name == "move":
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                self.port = probe.getsockname()[1]
            self.start()
            return str(self.port)
        elif name == "decoy":
            self.decoy = Relay(self.work, self.port)
            return str(self.decoy.port)
        elif name == "squat":
            self.stop()
            self.squatter = socket.socket()
            # Lets the bind ignore TIME_WAIT leftovers; a listening socket still blocks the PC.
            self.squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.squatter.bind((str(self.lan.ip), int(words[1])))
            self.squatter.listen()
        elif name == "unsquat":
            self.squatter.close()
        elif name == "relay-qr":
            self.relay = Relay(self.work, self.port)
            fields = self.command(["qr"]).split("|")
            self.code = fields[4]
            fields[2] = str(self.relay.port)
            return "|".join(fields)
        elif name == "answer-qr":
            self.answering = Relay(self.work, self.port, int(words[1]))
            fields = self.command(["qr"]).split("|")
            fields[2] = str(self.answering.port)
            return "|".join(fields)
        elif name == "relay-saw-code":
            return "yes" if self.code.encode() in self.relay.seen else "no"
        elif name == "devices":
            return ",".join(row["device_id"] for row in self.manage()["devices"])
        elif name == "revoke":
            self.manage({"action": "revoke", "device_id": words[1]})
        elif name == "switch-account":
            (self.work / "pc" / "recording-scope").write_text(secrets.token_hex(32))
        return "ok"


def main():
    lan = sys.argv[2] if sys.argv[1:2] == ["--lan"] else None
    with tempfile.TemporaryDirectory(prefix="rmios-check-") as folder:
        work = Path(folder).resolve()
        sources = [str(IOS / name) for name in
                   ("Contract.swift", "Vault.swift", "PersonalPCTrust.swift",
                    "LinkReconnectAdapter.swift", "SegmentUploader.swift",
                    "PersonalPCServiceImpl.swift", "Tests/protocol_check.swift")]
        subprocess.run(["xcrun", "swiftc", "-module-cache-path", str(work / "modules"),
                        "-o", str(work / "check"), *sources], check=True)
        pc = PC(work, lan)
        check = subprocess.Popen([str(work / "check"), *(["lan"] if lan else [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            for line in check.stdout:
                if line.startswith("@pc "):
                    check.stdin.write(pc.command(line.split()[1:]) + "\n")
                    check.stdin.flush()
                else:
                    print(line, end="", flush=True)
            code = check.wait(timeout=30)
            if code and (work / "pc.log").exists():
                print((work / "pc.log").read_text()[-4000:])
            return code
        finally:
            if check.poll() is None:
                check.kill()
            pc.stop()


if __name__ == "__main__":
    sys.exit(main())
