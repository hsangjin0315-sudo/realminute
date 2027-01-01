"""Tests for scripts/leak_check.py and its use in scripts/leak-guard.sh. Synthetic data only.

Run: python3 -m unittest scripts/test_leak_check.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import leak_check  # noqa: E402

PRIVATE = "새벼리컨설팅 가상 회의에서 김가상 책임이 다음 주 화요일까지 수질 측정 계획을 다시 보내기로 했다."
OTHER = "이 문장은 지문 목록과 아무 관련이 없는 완전히 다른 내용의 시험용 문장입니다."


def build(path: Path, *texts: str, max_docs: int = 3) -> None:
    stdin = "".join(json.dumps({"text": t}, ensure_ascii=False) + "\n" for t in texts)
    proc = subprocess.run([sys.executable, str(HERE / "leak_check.py"), "build", "--out", str(path),
                           "--max-docs", str(max_docs)], input=stdin, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        rc = leak_check.main(list(args))
    return rc, out.getvalue()


class FingerprintTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fp = self.tmp / "fingerprints.bin"
        build(self.fp, PRIVATE)

    def test_copied_text_is_found_without_printing_it(self):
        f = self.tmp / "case.py"
        f.write_text(f'EXAMPLE = """\n{PRIVATE}\n"""\n', encoding="utf-8")
        rc, out = run("fingerprint", "--fingerprints", str(self.fp), str(f))
        self.assertEqual(rc, 1)
        self.assertIn(f"{f}:2:", out)
        self.assertNotIn("수질", out)

    def test_spacing_and_punctuation_do_not_hide_a_copy(self):
        f = self.tmp / "case.md"
        f.write_text(PRIVATE.replace(" ", "  ").replace(".", "!"), encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(self.fp), str(f))[0], 1)

    def test_unrelated_text_is_clean(self):
        f = self.tmp / "case.md"
        f.write_text(OTHER, encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(self.fp), str(f)), (0, ""))

    def test_allow_block_suppresses_a_reviewed_false_positive(self):
        f = self.tmp / "case.md"
        f.write_text(PRIVATE, encoding="utf-8")
        allow = self.tmp / "allow.txt"
        allow.write_text(f"# reviewed\n{OTHER}\n%%\n{PRIVATE}\n", encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(self.fp), "--allow", str(allow), str(f))[0], 0)

    def test_boilerplate_shared_by_many_documents_is_dropped(self):
        fp = self.tmp / "many.bin"
        build(fp, PRIVATE, PRIVATE + " 하나", PRIVATE + " 둘")
        f = self.tmp / "case.md"
        f.write_text(PRIVATE, encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(fp), str(f))[0], 0)

    def test_mostly_digit_windows_are_ignored(self):
        digits = "2026100717133920261007171339202610071713392026"
        fp = self.tmp / "digits.bin"
        build(fp, digits)
        f = self.tmp / "case.txt"
        f.write_text(digits, encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(fp), str(f))[0], 0)

    def test_broken_fingerprint_file_is_an_error(self):
        bad = self.tmp / "bad.bin"
        bad.write_bytes(b"nope")
        f = self.tmp / "case.md"
        f.write_text(OTHER, encoding="utf-8")
        self.assertEqual(run("fingerprint", "--fingerprints", str(bad), str(f))[0], 2)


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.tree = Path(tempfile.mkdtemp())
        (self.tree / "demo").mkdir()
        (self.tree / "demo" / "a.md").write_text("가상 자료\n", encoding="utf-8")
        self.manifest = self.tree.parent / f"{self.tree.name}-manifest.txt"
        digest = leak_check.sha256(self.tree / "demo" / "a.md")
        self.manifest.write_text(f"# comment\n{digest}  demo/a.md\n", encoding="utf-8")

    def check(self):
        return run("manifest", "--manifest", str(self.manifest), "--tree", str(self.tree))

    def test_listed_data_passes(self):
        self.assertEqual(self.check(), (0, ""))

    def test_new_data_file_is_blocked(self):
        (self.tree / "server").mkdir()
        (self.tree / "server" / "sample_transcript.json").write_text("{}", encoding="utf-8")
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("server/sample_transcript.json: data file not in", out)

    def test_changed_data_file_is_blocked(self):
        (self.tree / "demo" / "a.md").write_text("바뀐 자료\n", encoding="utf-8")
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("demo/a.md: data file differs", out)

    def test_fixtures_anywhere_are_data(self):
        (self.tree / "server" / "tests" / "fixtures").mkdir(parents=True)
        (self.tree / "server" / "tests" / "fixtures" / "x.py").write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(self.check()[0], 1)

    def test_images_are_data(self):
        (self.tree / "docs").mkdir()
        (self.tree / "docs" / "screen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("docs/screen.png: data file not in", out)

    def test_utf16_text_is_data_whatever_its_name(self):
        (self.tree / "docs").mkdir()
        (self.tree / "docs" / "notes.md").write_bytes("가상 메모\n".encode("utf-16"))
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("docs/notes.md: data file not in", out)

    def test_bomless_utf16_text_is_data(self):
        (self.tree / "docs").mkdir()
        (self.tree / "docs" / "notes.md").write_bytes("synthetic note\n".encode("utf-16-le"))
        self.assertEqual(self.check()[0], 1)

    def test_code_and_config_are_not_data(self):
        for rel in ("server/app.py", "web/package.json", "web/tsconfig.app.json", "requirements-dev.txt",
                    ".github/workflows/ci.yml", "README.md"):
            (self.tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.tree / rel).write_text("{}", encoding="utf-8")
        self.assertEqual(self.check(), (0, ""))


@unittest.skipUnless(subprocess.run(["bash", "-c", "true"]).returncode == 0, "bash required")
class LeakGuardTest(unittest.TestCase):
    """leak-guard.sh wiring: fail closed when the private folder exists but fingerprints do not."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.scan = self.tmp / "scan"
        self.scan.mkdir()
        (self.scan / "note.md").write_text(OTHER + "\n", encoding="utf-8")
        self.guard = self.tmp / "guard"

    def guard_run(self, extra_env=None):
        env = {**os.environ, "REALMINUTE_PRIVATE_GUARD": str(self.guard), **(extra_env or {})}
        return subprocess.run(["bash", str(HERE / "leak-guard.sh"), str(self.scan)],
                              capture_output=True, text=True, env=env)

    def test_no_private_folder_skips_private_checks(self):
        proc = self.guard_run()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("fingerprint checks skipped", proc.stdout)

    def test_private_folder_without_fingerprints_blocks(self):
        self.guard.mkdir()
        proc = self.guard_run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("private fingerprints missing", proc.stdout)

    def test_copied_private_text_blocks(self):
        self.guard.mkdir()
        build(self.guard / "fingerprints.bin", PRIVATE)
        self.assertEqual(self.guard_run().returncode, 0)
        (self.scan / "leak.py").write_text(f'S = "{PRIVATE}"\n', encoding="utf-8")
        proc = self.guard_run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("leak.py:1:", proc.stdout)
        self.assertNotIn("수질", proc.stdout)

    def test_utf16_secret_and_email_block(self):
        for name, codec in (("bom.md", "utf-16"), ("le.md", "utf-16-le"), ("be.md", "utf-16-be"), ("w.md", "utf-32")):
            with self.subTest(name=name):
                path = self.scan / name
                path.write_bytes(("sk-" + "a" * 24 + "\nperson@example.com\n").encode(codec))
                proc = self.guard_run()
                path.unlink()
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(name, proc.stdout)
                self.assertIn("secret-like string", proc.stdout)

    def test_utf16_fingerprint_text_blocks(self):
        self.guard.mkdir()
        build(self.guard / "fingerprints.bin", PRIVATE)
        (self.scan / "leak.md").write_bytes(f"{PRIVATE}\n".encode("utf-16"))
        proc = self.guard_run()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("leak.md", proc.stdout)

    def test_manifest_check_runs_when_tree_is_given(self):
        (self.scan / "fixtures").mkdir()
        (self.scan / "fixtures" / "meeting.json").write_text("{}", encoding="utf-8")
        empty = self.tmp / "manifest.txt"
        empty.write_text("", encoding="utf-8")
        proc = self.guard_run({"LEAK_GUARD_TREE": str(self.scan), "LEAK_GUARD_MANIFEST": str(empty)})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("fixtures/meeting.json: data file not in", proc.stdout)


if __name__ == "__main__":
    unittest.main()
