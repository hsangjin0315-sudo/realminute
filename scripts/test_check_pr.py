import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "token = sk-" + "a" * 24 + "\n"
BOT = "1+dependabot[bot]@users.noreply.github.com"
HAS_MAPFILE = subprocess.run(["bash", "-c", "type mapfile"], capture_output=True).returncode == 0


@unittest.skipUnless(HAS_MAPFILE, "bash 4+ required")
class CheckPullRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / "repo"
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "REALMINUTE_PRIVATE_GUARD": str(self.tmp / "no-guard")}
        for rel in (".githooks/pre-push", "scripts/leak-guard.sh", "scripts/leak_check.py", "scripts/check_pr.py"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.repo / rel)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.com")
        self.base = self.commit("base.md", "base\n")
        self.git("switch", "-q", "-c", "topic")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, content, *options):
        (self.repo / name).write_text(content, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-qm", "change", *options)
        return self.git("rev-parse", "HEAD")

    def check(self, *options):
        head = self.git("rev-parse", "topic")
        self.git("switch", "-q", "--detach", self.base)
        proc = subprocess.run([sys.executable, "-I", "scripts/check_pr.py", self.base, head, *options],
                              cwd=self.repo, env=self.env, capture_output=True, text=True)
        return proc.returncode, proc.stdout + proc.stderr

    def test_signed_clean_commit_passes(self):
        self.commit("a.md", "clean\n", "-s")
        rc, out = self.check()
        self.assertEqual(rc, 0, out)

    def test_unsigned_commit_fails(self):
        head = self.commit("a.md", "clean\n")
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"DCO: commit {head[:12]}", out)

    def test_sign_off_by_someone_else_fails(self):
        self.commit("a.md", "clean\n", "--trailer", "Signed-off-by: o <other@example.com>")
        rc, out = self.check()
        self.assertEqual(rc, 1, out)

    def test_secret_removed_in_a_later_commit_fails(self):
        self.commit("a.md", SECRET, "-s")
        self.commit("a.md", "clean\n", "-s")
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("secret-like string", out)

    def test_secret_added_only_by_a_merge_commit_fails(self):
        self.commit("a.md", "clean\n", "-s")
        self.git("switch", "-q", "-c", "side", self.base)
        self.commit("b.md", "clean\n", "-s")
        self.git("switch", "-q", "topic")
        self.git("merge", "-q", "--no-ff", "--no-commit", "side")
        (self.repo / "merged.md").write_text(SECRET, encoding="utf-8")
        self.git("add", "merged.md")
        self.git("commit", "-qm", "merge")
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("secret-like string", out)

    def test_head_already_on_origin_is_still_scanned(self):
        head = self.commit("a.md", SECRET, "-s")
        self.git("update-ref", "refs/remotes/origin/topic", head)
        rc, out = self.check()
        self.assertEqual(rc, 1, out)

    def test_dependabot_commit_passes_only_on_a_dependabot_pull_request(self):
        self.commit("a.md", "bump\n", f"--author=dependabot[bot] <{BOT}>",
                    "--trailer", "Signed-off-by: dependabot[bot] <support@github.com>")
        self.git("branch", "-q", "keep")
        rc, out = self.check("--author", "dependabot[bot]")
        self.assertEqual(rc, 0, out)
        rc, out = self.check("--author", "someone")
        self.assertEqual(rc, 1, out)

    def test_private_source_repository_skips_the_sign_off_check(self):
        (self.repo / "scripts/export_public.py").write_text("", encoding="utf-8")
        self.commit("a.md", "clean\n")
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("DCO check skipped", out)


if __name__ == "__main__":
    unittest.main()
