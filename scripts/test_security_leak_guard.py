from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILL = "a1" * 20

SECRETS = {
    "npm": "npm_" + "a" * 36,
    "huggingface": "hf_" + FILL,
    "tailscale": "tskey-" + FILL,
    "google-oauth": "GOCSPX-" + FILL,
    "deepl": "-".join(["a" * 8, "b" * 4, "c" * 4, "d" * 4, "e" * 12]) + ":fx",
    "jwt": ".".join(["eyJ" + FILL, "eyJ" + FILL, FILL]),
    **{name: f"{name}={FILL}" for name in (
        "REALMINUTE_PROXY_SECRET", "MINUTES_INTAKE_PULL_TOKEN", "MINUTES_INTAKE_KEY_SECRET",
        "OPENCODE_SERVER_PASSWORD", "CLOUDFLARE_API_TOKEN", "DEEPL_AUTH_KEY")},
}
PLACEHOLDERS = "\n".join([
    "MINUTES_INTAKE_PULL_TOKEN=<토큰>",
    'REALMINUTE_PROXY_SECRET="$(openssl rand -hex 32)"',
    "MINUTES_INTAKE_KEY_SECRET=synthetic-" + FILL,
    "DEEPL_AUTH_KEY=example-" + FILL,
])


class LeakGuardSecretTest(unittest.TestCase):
    def guard(self, text: str | bytes, name: str = "note.md", denied: str = "") -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            scan = Path(tmp) / "scan"
            scan.mkdir()
            (scan / name).write_bytes((text.encode() if isinstance(text, str) else text) + b"\n")
            private = Path(tmp) / "guard"
            if denied:
                private.mkdir()
                (private / "block.txt").write_text(denied + "\n", encoding="utf-8")
            env = {**os.environ, "REALMINUTE_PRIVATE_GUARD": str(private)}
            env.pop("LEAK_GUARD_TREE", None)
            return subprocess.run(["bash", str(ROOT / "scripts" / "leak-guard.sh"), str(scan)],
                                  capture_output=True, text=True, env=env)

    def test_app_secrets_block_without_being_printed(self):
        for kind, secret in SECRETS.items():
            with self.subTest(kind=kind):
                proc = self.guard(secret)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("note.md:1", proc.stdout)
                self.assertNotIn(secret.split("=")[-1], proc.stdout)

    def test_no_part_of_the_line_or_file_name_brings_the_secret_back(self):
        secret = SECRETS["npm"]
        cases = {
            "colon in the file name": self.guard(secret, name="a:b.md"),
            "line-number look-alike after the secret": self.guard(f"{secret}:12:tail"),
            "byte that is not UTF-8": self.guard(secret.encode() + b" \xb0"),
        }
        for case, proc in cases.items():
            with self.subTest(case=case):
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("BLOCK secret-like string", proc.stdout)
                self.assertNotIn(secret, proc.stdout + proc.stderr)

    def test_other_findings_on_the_same_line_do_not_print_the_secret(self):
        for kind, secret in SECRETS.items():
            with self.subTest(kind=kind):
                proc = self.guard(f"Synthetic Name {secret}", denied="Synthetic Name")
                self.assertIn("BLOCK private denylist match", proc.stdout)
                self.assertIn("Synthetic Name", proc.stdout)
                self.assertNotIn(secret.split("=")[-1], proc.stdout)

    def test_email_findings_report_the_place_and_not_the_address(self):
        token = "ghp_" + "a" * 36
        cases = {
            "key in a URL": (f"https://{token}" + "@github.com/org/repo", token),
            "app secret before a host": (f"REALMINUTE_PROXY_SECRET={FILL}" + "@host.com", FILL),
            "plain address": ("someone" + "@corp.com", "someone"),
        }
        for case, (text, value) in cases.items():
            with self.subTest(case=case):
                proc = self.guard(text)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("real-looking email address (use example.com or *.example)\n  note.md:1\n", proc.stdout)
                self.assertNotIn(value, proc.stdout + proc.stderr)

    def test_placeholders_pass(self):
        proc = self.guard(PLACEHOLDERS)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_secret_files_are_ignored_and_the_env_example_is_not(self):
        def ignored(name: str) -> bool:
            return subprocess.run(["git", "check-ignore", "--no-index", "-q", name], cwd=ROOT).returncode == 0

        for name in ("intake-pull.env", "prod.env", "key.pem", "private.key", "cert.p12", "cert.pfx",
                     "accounts.sqlite", "accounts.sqlite3", "credentials.json", "pc-identity.json"):
            self.assertTrue(ignored(name), name)
        self.assertFalse(ignored(".env.example"))


if __name__ == "__main__":
    unittest.main()
