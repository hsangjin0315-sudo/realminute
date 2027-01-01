import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "token = sk-" + "a" * 24 + "\n"
ZERO = "0" * 40
HAS_MAPFILE = subprocess.run(["bash", "-c", "type mapfile"], capture_output=True).returncode == 0


@unittest.skipUnless(HAS_MAPFILE, "bash 4+ required")
class PrePushHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / "repo"
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "REALMINUTE_PRIVATE_GUARD": str(self.tmp / "no-guard")}
        for rel in (".githooks/pre-push", "scripts/leak-guard.sh", "scripts/leak_check.py"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.repo / rel)
        self.git("init", "-q")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.com")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit_then_remove(self, content):
        for data in (content, "clean\n"):
            (self.repo / "note.md").write_text(data, encoding="utf-8")
            self.git("add", "note.md")
            self.git("commit", "-qm", "change")

    def commit_office_file(self, rel):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as package:
            package.writestr("Contents/section0.xml", "<p>synthetic</p>")
        self.git("add", "-f", rel)
        subprocess.run([sys.executable, str(self.repo / "scripts/leak_check.py"), "manifest-update",
                        "--root", str(self.repo)], env=self.env, check=True, capture_output=True)
        self.git("add", "data-manifest.txt")
        self.git("commit", "-qm", "add office file")

    def push(self):
        head = self.git("rev-parse", "HEAD")
        return subprocess.run(["bash", ".githooks/pre-push", "origin"], cwd=self.repo, env=self.env,
                              input=f"refs/heads/x {head} refs/heads/x {ZERO}\n",
                              capture_output=True, text=True)

    def assert_secret_blocked(self, proc):
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("secret-like string", proc.stdout)
        self.assertIn("history/added-lines.", proc.stdout)

    def test_removed_secret_blocks(self):
        self.commit_then_remove(SECRET)
        self.assert_secret_blocked(self.push())

    def test_clean_history_passes(self):
        self.commit_then_remove("synthetic note\n")
        proc = self.push()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_removed_secret_after_nul_byte_blocks(self):
        # git calls a file binary only if a NUL is near its start.
        self.commit_then_remove("filler\n" * 2000 + "\0\n" + SECRET)
        self.assert_secret_blocked(self.push())

    def test_history_over_scanner_file_limit_is_split(self):
        filler = ("x" * 99 + "\n") * 60_000
        self.commit_then_remove(filler)
        proc = self.push()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.commit_then_remove(filler + SECRET)
        self.assert_secret_blocked(self.push())

    def test_splitter_failure_blocks(self):
        self.commit_then_remove("synthetic note\n")
        shim = self.tmp / "bin" / "python3"
        shim.parent.mkdir()
        shim.write_text('#!/bin/sh\n[ "$2" = -c ] && { cat >/dev/null; exit 1; }\n'
                        f'exec "{sys.executable}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        self.env["PATH"] = f"{shim.parent}{os.pathsep}{self.env['PATH']}"
        proc = self.push()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("could not collect added lines", proc.stderr)

    def test_office_files_in_allowed_folders_pass(self):
        for rel in ("demo/a.docx", "templates/hwpx/a.hwpx", "fixtures/synthetic/a.pdf"):
            self.commit_office_file(rel)
        proc = self.push()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_office_files_elsewhere_block(self):
        rels = ("a.docx", "docs/a.hwpx", "tip/demo/a.docx", "docs/templates/a.hwpx", "history/a.pdf")
        for rel in rels:
            self.commit_office_file(rel)
        proc = self.push()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("media/office file outside", proc.stdout)
        for rel in rels:
            self.assertIn(f"  {rel}\n", proc.stdout)


if __name__ == "__main__":
    unittest.main()
