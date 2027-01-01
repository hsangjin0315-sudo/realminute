from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def _run(code: str, env: dict) -> subprocess.CompletedProcess:
    here = Path(__file__).resolve().parents[1] / "src"
    full = (
        "import sys; sys.path.insert(0, %r); " % str(here)
    ) + code
    return subprocess.run(
        [sys.executable, "-c", full],
        capture_output=True, text=True, env=env, cwd=str(here.parent),
    )


_BEFORE_MODULE = "realminute.transcribe"
_AFTER_MODULE = "json"
_AFTER_CLI = "synthctx --late-931"

_CHECKS = """
late = os.environ["MINUTES_REPO_ROOT"]
late_cli = os.environ["MINUTES_SEARCH_CLI"]
late_script = os.environ["MINUTES_TRANSCRIBE_SCRIPT"]

check("repo_root", str(c.repo_root()) == late)
check("job_repo_root", str(j.repo_root()) == late)
check("workdir", str(j.resolve_agent_workdir()) == late)
check("snapshots", str(c.REPO_ROOT) == late and str(j.REPO_ROOT) == late)
check("transcribe_module", c.transcribe_module() == _after_module.__name__)
check("transcriber", c._transcriber() is _after_module)
check("transcribe_command", c.transcribe_command() == [sys.executable, str(Path(late_script).resolve())])
check("search_cli", j.search_cli() == late_cli)
check("tool_cmd", j.search_tool_cmd({}) == late_cli + ' search "<질의>"')
check("skill_prompt", late_cli in j._build_skill_agent_prompt())
check("skill_prompt_snapshot", late_cli in j.SKILL_AGENT_PROMPT)
check("review_prompt_snapshot", late_cli in j.REVIEW_AGENT_PROMPT)
check("agent_config", late_cli in j.build_output_agent_config()["agents"][j.SKILL_AGENT_NAME]["system"])
check("skill_inputs", str(j.DEFAULT_SKILL_INPUTS[0]).startswith(late))
check("review_inputs", str(j.DEFAULT_REVIEW_INPUTS[0]).startswith(late))

skill_dir = Path(j.DEFAULT_SKILL_INPUTS[0]).parent
session = Path(late) / "recordings" / "session"
bundle = session / "bundle.md"
copy = j.agent_copy(session) / skill_dir.relative_to(late)
for name in ("SKILL.md", "references/meeting-master-schema.md", "references/writing-guide.md", "references/review-checklist.md"):
    (skill_dir / name).parent.mkdir(parents=True, exist_ok=True)
    (skill_dir / name).write_text("synthetic", encoding="utf-8")
def attached(argv):
    return {argv[i + 1] for i, a in enumerate(argv) if a == "-f"}
authoring = j.build_authoring_argv(bundle, {}, {}, session)
check("authoring_rules", {str(copy / name) for name in ("SKILL.md", "references/meeting-master-schema.md", "references/writing-guide.md")} <= attached(authoring))
check("authoring_standalone", "--standalone" in authoring and "--dir" not in authoring)
claude = j.build_claude_authoring_argv(bundle, {}, {}, session)
check("claude_skills", f"- {copy / 'SKILL.md'}" in claude[2])
check("no_originals", not any(str(skill_dir) in arg for arg in (*authoring, *claude)))
check("review_skills", str(copy / "references/review-checklist.md") in attached(j.build_review_argv(bundle, {}, {}, session, (), 1, 2)))

print("OK" if not problems else "FAIL: " + ",".join(problems))
"""


class TestLateHostSettings931(unittest.TestCase):
    def _env(self, first: str) -> dict:
        env = dict(os.environ)
        env["MINUTES_REPO_ROOT"] = first
        env["MINUTES_TRANSCRIBE_SCRIPT"] = ""
        env["MINUTES_TRANSCRIBE_MODULE"] = _BEFORE_MODULE
        for name in (
            "MINUTES_SEARCH_CLI",
            "MINUTES_SEARCH_TOOL_CMD",
            "MINUTES_AGENT_DIR",
            "MINUTES_HOSTED_MODE",
            "MINUTES_CLAUDE_AUTHOR_TOOLS",
            "MINUTES_CLAUDE_REVIEW_TOOLS",
        ):
            env.pop(name, None)
        return env

    def test_config_and_job_follow_late_env(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as late:
            late = str(Path(late).resolve())
            script = str(Path(late) / "synth_transcribe.py")
            code = "\n".join([
                "import json as _after_module",
                "import os",
                "import sys",
                "from pathlib import Path",
                "import realminute.recording.config as c",
                "import realminute.job as j",
                "problems = []",
                "def check(name, cond):",
                "    if not cond:",
                "        problems.append(name)",
                f"os.environ['MINUTES_REPO_ROOT'] = {late!r}",
                f"os.environ['MINUTES_TRANSCRIBE_SCRIPT'] = {script!r}",
                f"os.environ['MINUTES_TRANSCRIBE_MODULE'] = {_AFTER_MODULE!r}",
                f"os.environ['MINUTES_SEARCH_CLI'] = {_AFTER_CLI!r}",
                "c.refresh_host_settings(); j.refresh_host_settings()",
                _CHECKS,
            ])
            proc = _run(code, self._env(first))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OK", proc.stdout, proc.stdout + proc.stderr)
            self.assertNotIn("FAIL", proc.stdout)

    def test_ensure_host_refreshes_already_imported_settings(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as late:
            late = str(Path(late).resolve())
            code = "\n".join([
                "import json as _after_module",
                "import os",
                "import sys",
                "from pathlib import Path",
                "import realminute.recording.config as c, realminute.job as j",
                "import realminute.web as w",
                "problems = []",
                "def check(name, cond):",
                "    if not cond:",
                "        problems.append(name)",
                f"LATE = {late!r}",
                f"LATE_SCRIPT = {str(Path(late) / 'synth_transcribe.py')!r}",
                f"LATE_MODULE = {_AFTER_MODULE!r}",
                f"LATE_CLI = {_AFTER_CLI!r}",
                "def _host_init():",
                "    os.environ['MINUTES_REPO_ROOT'] = LATE",
                "    os.environ['MINUTES_TRANSCRIBE_SCRIPT'] = LATE_SCRIPT",
                "    os.environ['MINUTES_TRANSCRIBE_MODULE'] = LATE_MODULE",
                "    os.environ['MINUTES_SEARCH_CLI'] = LATE_CLI",
                "w.configure(host_init=_host_init)",
                "w._HOST_READY = False",
                "w._ensure_host()",
                _CHECKS,
            ])
            proc = _run(code, self._env(first))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OK", proc.stdout, proc.stdout + proc.stderr)
            self.assertNotIn("FAIL", proc.stdout)


if __name__ == "__main__":
    unittest.main()
