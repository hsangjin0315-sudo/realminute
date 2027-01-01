import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import scoped_tests


class PlanForPathsTest(unittest.TestCase):
    def test_server_source_runs_backend(self):
        plan = scoped_tests.plan_for_paths(["server/src/realminute/web.py"])
        self.assertEqual(plan.suites, ["server", "connect"])
        self.assertIn("server+connect", plan.reason)

    def test_connect_source_runs_backend(self):
        plan = scoped_tests.plan_for_paths(["connect/src/realminute_connect/adapter.py"])
        self.assertEqual(plan.suites, ["server", "connect"])

    def test_server_test_runs_backend(self):
        plan = scoped_tests.plan_for_paths(["server/tests/test_live.py"])
        self.assertEqual(plan.suites, ["server", "connect"])

    def test_connect_test_runs_backend(self):
        plan = scoped_tests.plan_for_paths(["connect/tests/test_markdown_folder.py"])
        self.assertEqual(plan.suites, ["server", "connect"])

    def test_web_source_runs_web_only(self):
        plan = scoped_tests.plan_for_paths(["apps/web/src/App.tsx"])
        self.assertEqual(plan.suites, ["web"])

    def test_web_test_runs_web_only(self):
        plan = scoped_tests.plan_for_paths(["apps/web/src/lib/live-core.test.ts"])
        self.assertEqual(plan.suites, ["web"])

    def test_intake_source_and_tests_run_intake_only(self):
        for path in ("apps/intake/src/index.ts", "apps/intake/src/batch.test.ts",
                     "apps/intake/tests/cloud-recording.e2e.cjs"):
            plan = scoped_tests.plan_for_paths([path])
            self.assertEqual(plan.suites, ["intake"], path)

    def test_intake_coarse_step_runs_npm_test(self):
        plan = scoped_tests.TestPlan(["intake"], "r")
        steps = scoped_tests.coarse_steps(plan, "/py", False)
        self.assertEqual([step["argv"] for step in steps], [["npm", "test"]])
        self.assertEqual(steps[0]["cwd"], "apps/intake")

    def test_backend_and_web_changes_run_all(self):
        plan = scoped_tests.plan_for_paths(["server/src/realminute/job.py", "apps/web/src/App.tsx"])
        self.assertEqual(plan.suites, ["server", "connect", "web"])

    def test_shared_paths_widen_to_full(self):
        for path in ("scripts/merge_gate.py", ".agents/harness/profile.toml", "server/src/realminute/job.py"):
            plan = scoped_tests.plan_for_paths([path, "scripts/merge_gate.py"])
            self.assertEqual(plan.suites, ["server", "connect", "web", "intake"], path)

    def test_unknown_paths_widen_to_full(self):
        plan = scoped_tests.plan_for_paths(["some/new/place.py"])
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        self.assertIn("full", plan.reason)

    def test_config_paths_widen_to_full(self):
        plan = scoped_tests.plan_for_paths(["eval/some_check.py"])
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])

    def test_package_config_widens_to_full(self):
        for path in ("server/pyproject.toml", "connect/pyproject.toml", "apps/web/package.json",
                      "apps/web/vite.config.ts"):
            plan = scoped_tests.plan_for_paths([path])
            self.assertEqual(plan.suites, ["server", "connect", "web", "intake"], path)

    def test_conftest_widens_to_full(self):
        for path in ("server/tests/conftest.py", "connect/tests/conftest.py"):
            plan = scoped_tests.plan_for_paths([path])
            self.assertEqual(plan.suites, ["server", "connect", "web", "intake"], path)

    def test_harness_docs_widen_to_full(self):
        plan = scoped_tests.plan_for_paths([".agents/harness/README.md"])
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])

    def test_code_under_docs_or_templates_widens_to_full(self):
        for path in ("docs/helper.py", "templates/starter.py"):
            plan = scoped_tests.plan_for_paths([path])
            self.assertEqual(plan.suites, ["server", "connect", "web", "intake"], path)

    def test_docs_only_runs_nothing(self):
        plan = scoped_tests.plan_for_paths(["README.md", "docs/design-principles.md"])
        self.assertEqual(plan.suites, [])
        self.assertIn("docs-only", plan.reason)

    def test_docs_do_not_skip_mixed_code(self):
        plan = scoped_tests.plan_for_paths(["README.md", "server/src/realminute/job.py"])
        self.assertEqual(plan.suites, ["server", "connect"])

    def test_deleted_paths_map_by_prefix(self):
        plan = scoped_tests.plan_for_paths(["server/src/realminute/removed_module.py"])
        self.assertEqual(plan.suites, ["server", "connect"])

    def test_ignored_scratch_runs_nothing(self):
        plan = scoped_tests.plan_for_paths([".audit/scoped-tests.todo.md"])
        self.assertEqual(plan.suites, [])


class FocusValidationTest(unittest.TestCase):
    def test_valid_file_and_nodeid(self):
        focus, error = scoped_tests.validate_focus(
            ["server/tests/test_live.py", "connect/tests/test_markdown_folder.py::Test::test_x"])
        self.assertEqual(focus, ["server/tests/test_live.py",
                                 "connect/tests/test_markdown_folder.py::Test::test_x"])
        self.assertEqual(error, "")

    def test_rejects_traversal_absolute_option_and_outside_roots(self):
        for target in ("../server/tests/test_live.py", "/etc/passwd",
                       "-q", "server/src/realminute/job.py",
                       "server/tests/test_live.py::", "apps/web/src/App.tsx"):
            focus, error = scoped_tests.validate_focus([target])
            self.assertIsNone(focus, target)
            self.assertIn("invalid focus target", error)

    def test_rejects_conftest_and_missing_file(self):
        focus, _ = scoped_tests.validate_focus(["server/tests/conftest.py"])
        self.assertIsNone(focus)
        focus, error = scoped_tests.validate_focus(["server/tests/test_no_such_file_xyz.py"])
        self.assertIsNone(focus)
        self.assertIn("unknown focus target", error)


class TempRepoCollectionTest(unittest.TestCase):
    def _make_repo(self, tmp: str) -> Path:
        root = Path(tmp)
        for cmd in (["init", "-q"], ["config", "user.email", "t@example.com"],
                    ["config", "user.name", "t"], ["config", "commit.gpgsign", "false"]):
            self.assertEqual(subprocess.run(["git", *cmd], cwd=root,
                                            capture_output=True).returncode, 0, cmd)
        (root / "server" / "src").mkdir(parents=True)
        (root / "server" / "src" / "a.py").write_text("x = 1\n")
        for cmd in (["add", "."], ["commit", "-qm", "init"]):
            self.assertEqual(subprocess.run(["git", *cmd], cwd=root,
                                            capture_output=True).returncode, 0, cmd)
        return root

    def test_staged_unstaged_untracked_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_repo(tmp)
            (root / "server" / "src" / "staged.py").write_text("y = 2\n")
            subprocess.run(["git", "add", "server/src/staged.py"], cwd=root, check=True,
                           capture_output=True)
            (root / "server" / "src" / "a.py").write_text("x = 3\n")
            (root / "server" / "src" / "untracked.py").write_text("z = 4\n")
            subprocess.run(["git", "mv", "server/src/a.py", "server/src/renamed.py"],
                           cwd=root, check=True, capture_output=True)
            paths, error = scoped_tests.collect_changed_paths("HEAD", cwd=root)
            self.assertEqual(error, "")
            for name in ("server/src/staged.py", "server/src/renamed.py",
                         "server/src/untracked.py"):
                self.assertIn(name, paths)

    def test_git_failure_fails_closed(self):
        with mock.patch.object(scoped_tests, "_run_git", return_value=(None, "boom, widened to full")):
            paths, error = scoped_tests.collect_changed_paths("HEAD", cwd=scoped_tests.ROOT)
            self.assertEqual(paths, [])
            self.assertIn("widened to full", error)

    def test_malformed_output_fails_closed(self):
        proc = subprocess.CompletedProcess(["git"], 0, "bogus-no-status", "")
        with mock.patch.object(scoped_tests, "_run_git", return_value=(proc, "")):
            paths, error = scoped_tests.collect_changed_paths("HEAD", cwd=scoped_tests.ROOT)
            self.assertEqual(paths, [])
            self.assertIn("malformed", error)


class RunBehaviorTest(unittest.TestCase):
    def test_backend_sets_pythonpath_and_interpreter(self):
        seen: dict[str, object] = {}

        def fake_run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
            seen["argv"] = argv
            seen["env"] = env
            seen["cwd"] = cwd
            return 0

        with mock.patch.object(scoped_tests, "run_command", side_effect=fake_run):
            code = scoped_tests.run_plan(scoped_tests.TestPlan(["server", "connect"], "r"),
                                         python="/custom/python")
        self.assertEqual(code, 0)
        self.assertEqual(seen["argv"][:2], ["/custom/python", "-m"])
        self.assertEqual(seen["env"]["PYTHONPATH"], "server/src:connect/src")

    def test_focus_replaces_backend_targets(self):
        seen: dict[str, object] = {}

        def fake_backend(targets: list[str], python: str) -> int:
            seen["targets"] = targets
            return 0

        plan = scoped_tests.TestPlan(["server", "connect"], "r")
        with mock.patch.object(scoped_tests, "run_backend", side_effect=fake_backend):
            with mock.patch.object(scoped_tests, "run_command", return_value=0):
                code = scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["targets"], ["server/tests/test_live.py"])

    def test_missing_executable_returns_nonzero(self):
        code = scoped_tests.run_command(["definitely-missing-binary-xyz-123"], cwd=scoped_tests.ROOT)
        self.assertEqual(code, scoped_tests.MISSING_EXECUTABLE)
        self.assertNotEqual(code, 0)

    def test_focus_with_full_is_rejected(self):
        plan = scoped_tests.TestPlan(["server", "connect", "web", "intake"], "r")
        self.assertEqual(scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"], full=True), 2)
        self.assertEqual(scoped_tests.main(["--focus", "server/tests/test_live.py", "--full"]), 2)

    def test_invalid_focus_exits_nonzero(self):
        self.assertEqual(scoped_tests.main(["--focus", "../escape.py"]), 2)


class FocusDispatchTest(unittest.TestCase):
    def test_focus_runs_when_plan_empty(self):
        seen: dict[str, object] = {}
        plan = scoped_tests.TestPlan([], "docs-only change")

        def fake_backend(targets: list[str], python: str) -> int:
            seen["targets"] = targets
            return 0

        with mock.patch.object(scoped_tests, "run_backend", side_effect=fake_backend):
            with mock.patch.object(scoped_tests, "run_command") as web:
                code = scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["targets"], ["server/tests/test_live.py"])
        web.assert_not_called()

    def test_focus_runs_only_named_targets_on_web_only_plan(self):
        calls: list[str] = []
        plan = scoped_tests.TestPlan(["web"], "changed scopes cover web")

        def fake_backend(targets: list[str], python: str) -> int:
            calls.append("backend:" + " ".join(targets))
            return 0

        def fake_scripts(targets: list[str], python: str) -> int:
            calls.append("scripts:" + " ".join(targets))
            return 0

        def fake_run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
            calls.append("web:" + " ".join(argv))
            return 0

        focus = ["connect/tests/test_markdown_folder.py",
                 "scripts/test_scoped_tests.py",
                 "apps/web/src/lib/live-core.test.ts"]
        with mock.patch.object(scoped_tests, "run_backend", side_effect=fake_backend):
            with mock.patch.object(scoped_tests, "run_scripts", side_effect=fake_scripts):
                with mock.patch.object(scoped_tests, "run_command", side_effect=fake_run):
                    code = scoped_tests.run_plan(plan, focus=focus)
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["backend:connect/tests/test_markdown_folder.py",
                                 "scripts:scripts/test_scoped_tests.py",
                                 "web:node --test --experimental-strip-types --no-warnings "
                                 "--test-concurrency=1 src/lib/live-core.test.ts"])

    def test_focus_backend_failure_skips_later_steps(self):
        plan = scoped_tests.TestPlan(["web"], "changed scopes cover web")
        with mock.patch.object(scoped_tests, "run_backend", return_value=3):
            with mock.patch.object(scoped_tests, "run_scripts") as scripts:
                with mock.patch.object(scoped_tests, "run_command") as web:
                    code = scoped_tests.run_plan(
                        plan, focus=["server/tests/test_live.py",
                                     "scripts/test_scoped_tests.py",
                                     "apps/web/src/lib/live-core.test.ts"])
        self.assertEqual(code, 3)
        scripts.assert_not_called()
        web.assert_not_called()


class AgentsInfraTest(unittest.TestCase):
    def test_agents_md_at_any_nesting_widens_to_full(self):
        for path in ("AGENTS.md", "docs/nested/AGENTS.md", ".agents/skills/AGENTS.md",
                     "server/src/AGENTS.md", "apps/web/src/AGENTS.md"):
            plan = scoped_tests.plan_for_paths([path])
            self.assertEqual(plan.suites, ["server", "connect", "web", "intake"], path)

    def test_agents_md_never_docs_only(self):
        plan = scoped_tests.plan_for_paths(["AGENTS.md", "README.md"])
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])


class StrictStreamTest(unittest.TestCase):
    def test_valid_rename_record_accepted(self):
        paths, error = scoped_tests._parse_name_status_z("R100\0old.py\0new.py\0")
        self.assertEqual(paths, ["old.py", "new.py"])
        self.assertEqual(error, "")

    def test_missing_final_nul_rejected(self):
        paths, error = scoped_tests._parse_name_status_z("M\0server/src/a.py")
        self.assertIsNone(paths)
        self.assertIn("malformed", error)

    def test_invalid_status_tokens_rejected(self):
        for stream in ("Malformed\0server/src/a.py\0", "RXYZ\0a\0b\0",
                       "R101\0a\0b\0", "R100\0only-one\0", "M\0\0",
                       "R\0a\0b\0", "C\0a\0b\0"):
            paths, error = scoped_tests._parse_name_status_z(stream)
            self.assertIsNone(paths, stream)
            self.assertIn("malformed", error)

    def test_truncated_untracked_stream_rejected(self):
        paths, error = scoped_tests._parse_untracked_z("README.md")
        self.assertIsNone(paths)
        self.assertIn("malformed", error)

    def test_valid_untracked_streams_accepted(self):
        self.assertEqual(scoped_tests._parse_untracked_z("")[0], [])
        self.assertEqual(scoped_tests._parse_untracked_z("a.py\0b.py\0")[0], ["a.py", "b.py"])

    def test_malformed_untracked_fails_collection_closed(self):
        good = subprocess.CompletedProcess(["git"], 0, "", "")
        bad = subprocess.CompletedProcess(["git"], 0, "truncated-no-nul", "")
        calls = {"n": 0}

        def fake_run(args: list[str], cwd: Path):
            calls["n"] += 1
            if args[0] == "ls-files":
                return bad, ""
            return good, ""

        with mock.patch.object(scoped_tests, "_run_git", side_effect=fake_run):
            paths, error = scoped_tests.collect_changed_paths("HEAD", cwd=scoped_tests.ROOT)
        self.assertEqual(paths, [])
        self.assertIn("malformed", error)


class WorktreeFallbackTest(unittest.TestCase):
    def test_invalid_base_widens_to_full(self):
        plan = scoped_tests.plan_for_worktree("refs/heads/does-not-exist-xyz", force_full=False)
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        self.assertIn("invalid git base", plan.reason)

    def test_missing_base_widens_to_full(self):
        plan = scoped_tests.plan_for_worktree("", force_full=False)
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        self.assertIn("invalid git base", plan.reason)

    def test_flag_like_base_is_not_a_git_flag(self):
        plan = scoped_tests.plan_for_worktree("--upload-pack", force_full=False)
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        self.assertIn("invalid git base", plan.reason)

    def test_explicit_full(self):
        plan = scoped_tests.plan_for_worktree("origin/main", force_full=True)
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        self.assertIn("--full", plan.reason)

    def test_format_plan_is_observable(self):
        plan = scoped_tests.TestPlan(["server", "connect"], "changed scopes cover server+connect")
        formatted = scoped_tests.format_plan(plan)
        self.assertIn("server+connect", formatted)
        self.assertIn("reason", formatted)


class FocusRootsTest(unittest.TestCase):
    def test_valid_scripts_and_web_targets(self):
        targets = ["scripts/test_scoped_tests.py",
                   "scripts/test_scoped_tests.py::PlanForPathsTest::test_docs_only_runs_nothing",
                   "apps/web/src/lib/live-core.test.ts"]
        focus, error = scoped_tests.validate_focus(targets)
        self.assertEqual(focus, targets)
        self.assertEqual(error, "")

    def test_rejects_web_node_ids_and_foreign_types(self):
        for target in ("apps/web/src/lib/live-core.test.ts::live-core",
                       "apps/web/src/App.tsx",
                       "apps/web/package.json",
                       "scripts/merge_gate.py",
                       "scripts/scoped_tests.py",
                       "server/src/realminute/job.py"):
            focus, error = scoped_tests.validate_focus([target])
            self.assertIsNone(focus, target)
            self.assertIn("invalid focus target", error)

    def test_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as scope:
            with tempfile.NamedTemporaryFile(suffix=".py", delete=False) as tmp:
                tmp.write(b"x = 1\n")
                outside = tmp.name
            try:
                root = Path(scope)
                (root / "scripts").mkdir()
                (root / "scripts" / "test_escape_784.py").symlink_to(outside)
                with mock.patch.object(scoped_tests, "ROOT", root):
                    focus, error = scoped_tests.validate_focus(["scripts/test_escape_784.py"])
            finally:
                Path(outside).unlink()
        self.assertIsNone(focus)
        self.assertIn("invalid focus target", error)


class FocusStepsTest(unittest.TestCase):
    def test_groups_backend_scripts_web_in_order(self):
        steps = scoped_tests.focus_steps(
            ["apps/web/src/lib/live-core.test.ts",
             "scripts/test_scoped_tests.py",
             "connect/tests/test_markdown_folder.py::test_korean_particles_match"],
            "/custom/python")
        self.assertEqual([step["suite"] for step in steps], ["backend", "scripts", "web"])
        self.assertEqual(steps[0]["argv"][:2], ["/custom/python", "-m"])
        self.assertEqual(steps[0]["cwd"], ".")
        self.assertEqual(steps[1]["argv"][:2], ["/custom/python", "-m"])
        self.assertEqual(steps[2]["argv"],
                         ["node", "--test", "--experimental-strip-types", "--no-warnings",
                          "--test-concurrency=1", "src/lib/live-core.test.ts"])
        self.assertEqual(steps[2]["cwd"], "apps/web")

    def test_run_steps_short_circuits(self):
        calls: list[str] = []

        def fake_scripts(targets: list[str], python: str) -> int:
            calls.append("scripts")
            return 3

        steps = scoped_tests.focus_steps(
            ["server/tests/test_live.py", "scripts/test_scoped_tests.py",
             "apps/web/src/lib/live-core.test.ts"], "/py")
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", return_value=0):
            with mock.patch.object(scoped_tests, "run_scripts", side_effect=fake_scripts):
                with mock.patch.object(scoped_tests, "run_command") as web:
                    code = scoped_tests.run_steps(steps, "/py", commands)
        self.assertEqual(code, 3)
        self.assertEqual(calls, ["scripts"])
        web.assert_not_called()
        self.assertEqual(commands, [step["argv"] for step in steps[:2]])

    def test_run_steps_records_only_attempted_commands(self):
        steps = scoped_tests.focus_steps(
            ["server/tests/test_live.py", "apps/web/src/lib/live-core.test.ts"], "/py")
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", return_value=3):
            with mock.patch.object(scoped_tests, "run_command") as web:
                code = scoped_tests.run_steps(steps, "/py", commands)
        self.assertEqual(code, 3)
        web.assert_not_called()
        self.assertEqual(commands, [steps[0]["argv"]])

    def test_full_install_failure_excludes_later_commands(self):
        plan = scoped_tests.TestPlan(["server", "connect", "web", "intake"], "r")
        steps = scoped_tests.coarse_steps(plan, "/py", True)

        def fake_run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
            return 1 if argv[:2] == ["npm", "ci"] else 0

        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", return_value=0):
            with mock.patch.object(scoped_tests, "run_scripts", return_value=0):
                with mock.patch.object(scoped_tests, "run_command", side_effect=fake_run):
                    code = scoped_tests.run_steps(steps, "/py", commands)
        self.assertEqual(code, 1)
        self.assertEqual(commands, [steps[0]["argv"], steps[1]["argv"],
                                    ["npm", "ci", "--no-audit", "--no-fund", "--log-level=error"]])

    def test_interrupted_step_keeps_attempted_commands(self):
        steps = scoped_tests.focus_steps(
            ["server/tests/test_live.py", "apps/web/src/lib/live-core.test.ts"], "/py")
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", side_effect=KeyboardInterrupt):
            with mock.patch.object(scoped_tests, "run_command") as web:
                with self.assertRaises(KeyboardInterrupt):
                    scoped_tests.run_steps(steps, "/py", commands)
        web.assert_not_called()
        self.assertEqual(commands, [steps[0]["argv"]])

    def test_web_step_uses_canonical_flags_at_concurrency_one(self):
        seen: dict[str, object] = {}

        def fake_run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
            seen["argv"] = argv
            seen["cwd"] = cwd
            return 0

        steps = scoped_tests.focus_steps(["apps/web/src/lib/live-core.test.ts"], "/py")
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_command", side_effect=fake_run):
            code = scoped_tests.run_steps(steps, "/py", commands)
        self.assertEqual(code, 0)
        self.assertEqual(seen["argv"],
                         ["node", "--test", "--experimental-strip-types", "--no-warnings",
                          "--test-concurrency=1", "src/lib/live-core.test.ts"])
        self.assertEqual(seen["cwd"], scoped_tests.ROOT / "apps" / "web")
        self.assertEqual(commands, [seen["argv"]])

    def test_coarse_web_step_runs_whole_glob_at_concurrency_one(self):
        plan = scoped_tests.TestPlan(["web"], "changed scopes cover web")
        steps = scoped_tests.coarse_steps(plan, "/py", False)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["argv"][:5],
                         ["node", "--test", "--experimental-strip-types", "--no-warnings",
                          "--test-concurrency=1"])
        self.assertEqual(steps[0]["argv"][5:], [scoped_tests.WEB_COARSE_GLOB])
        self.assertEqual(steps[0]["targets"], [scoped_tests.WEB_COARSE_GLOB])
        self.assertEqual(steps[0]["cwd"], "apps/web")

    def test_coarse_full_web_step_runs_single_aggregate_test_command(self):
        plan = scoped_tests.TestPlan(["server", "connect", "web", "intake"], "r")
        steps = scoped_tests.coarse_steps(plan, "/py", True)
        self.assertEqual([step["suite"] for step in steps],
                         ["scripts", "backend", "web", "web", "web", "web", "intake", "intake", "intake"])
        self.assertEqual(steps[0]["argv"],
                         ["/py", "-m", "pytest", "scripts", "-q", "-p", "no:cacheprovider"])
        self.assertEqual(steps[1]["argv"],
                         ["/py", "-m", "pytest", "server/tests", "connect/tests",
                          "-q", "-p", "no:cacheprovider"])
        self.assertEqual([step["argv"] for step in steps[2:]],
                         [["npm", "ci", "--no-audit", "--no-fund", "--log-level=error"],
                          ["npm", "run", "test:full"],
                          ["npm", "run", "build"],
                          ["npm", "run", "test:browser:built"],
                          ["npm", "ci", "--no-audit", "--no-fund", "--log-level=error"],
                          ["npm", "run", "typecheck"],
                          ["npm", "test"]])
        self.assertTrue(all(step["cwd"] == "apps/web" for step in steps[2:6]))
        self.assertTrue(all(step["cwd"] == "apps/intake" for step in steps[6:]))

    def test_web_tiers_partition_every_original_file_exactly_once(self):
        web_root = scoped_tests.ROOT / "apps" / "web"
        full = sorted(str(p.relative_to(web_root)) for p in web_root.glob("src/**/*.test.ts")
                      if p.is_file())
        fast = scoped_tests.web_fast_files()
        self.assertEqual(sorted(fast + list(scoped_tests.WEB_INTEGRATION_TESTS)), full)
        self.assertEqual(len(set(fast)), len(fast))
        self.assertFalse(set(fast) & set(scoped_tests.WEB_INTEGRATION_TESTS))
        for name in scoped_tests.WEB_INTEGRATION_TESTS:
            self.assertTrue((web_root / name).is_file())

    def test_npm_scripts_partition_the_same_files_as_scoped_runs(self):
        web_root = scoped_tests.ROOT / "apps" / "web"
        scripts = json.loads((web_root / "package.json").read_text())["scripts"]
        selected = {}
        for name in ("test", "test:integration", "test:full"):
            capture = subprocess.run(
                ["bash", "-c", 'node() { printf "%s\\0" "$@"; }; ' + scripts[name]],
                cwd=web_root, capture_output=True, check=True,
            )
            patterns = [arg for arg in capture.stdout.decode().split("\0")
                        if arg and not arg.startswith("--")]
            expand = subprocess.run(
                ["node", "--input-type=module", "-e",
                 "import { globSync } from 'node:fs'; "
                 "console.log(JSON.stringify(JSON.parse(process.argv[1]).flatMap(p => globSync(p))))",
                 json.dumps(patterns)],
                cwd=web_root, capture_output=True, text=True, check=True,
            )
            selected[name] = sorted(json.loads(expand.stdout))
        full = sorted(str(p.relative_to(web_root)) for p in web_root.glob("src/**/*.test.ts")
                      if p.is_file())
        self.assertEqual(selected["test:full"], full)
        self.assertEqual(selected["test"], scoped_tests.web_fast_files())
        self.assertEqual(selected["test:integration"], list(scoped_tests.WEB_INTEGRATION_TESTS))
        self.assertEqual(sorted(selected["test"] + selected["test:integration"]), full)

    def test_scripts_run_without_forced_pythonpath(self):
        seen: dict[str, object] = {}

        def fake_run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
            seen["argv"] = argv
            seen["env"] = env
            seen["cwd"] = cwd
            return 0

        with mock.patch.object(scoped_tests, "run_command", side_effect=fake_run):
            code = scoped_tests.run_scripts(["scripts/test_scoped_tests.py"], "/custom/python")
        self.assertEqual(code, 0)
        self.assertEqual(seen["argv"][:2], ["/custom/python", "-m"])
        self.assertIsNone(seen["env"])
        self.assertEqual(seen["cwd"], scoped_tests.ROOT)


class PlanJsonTest(unittest.TestCase):
    def _plan_json(self, argv: list[str]) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = scoped_tests.main(argv)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_plan_json_lists_focus_steps_without_running(self):
        with mock.patch.object(scoped_tests, "run_backend",
                               side_effect=AssertionError("must not run")):
            with mock.patch.object(scoped_tests, "run_command",
                                   side_effect=AssertionError("must not run")):
                payload = self._plan_json(["--plan", "--json", "--base", "HEAD",
                                           "--focus", "connect/tests/test_markdown_folder.py"])
        self.assertEqual(payload["schema"], scoped_tests.PLAN_SCHEMA)
        self.assertEqual(payload["focus"], ["connect/tests/test_markdown_folder.py"])
        self.assertEqual(len(payload["steps"]), 1)
        step = payload["steps"][0]
        self.assertEqual(step["suite"], "backend")
        self.assertIn("connect/tests/test_markdown_folder.py", step["argv"])
        self.assertEqual(step["cwd"], ".")

    def test_plan_matches_run_commands_for_focused_and_coarse(self):
        focus = ["connect/tests/test_markdown_folder.py",
                 "scripts/test_scoped_tests.py",
                 "apps/web/src/lib/live-core.test.ts"]
        focus_steps = scoped_tests.focus_steps(focus, "/py")
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", return_value=0):
            with mock.patch.object(scoped_tests, "run_scripts", return_value=0):
                with mock.patch.object(scoped_tests, "run_command", return_value=0):
                    code = scoped_tests.run_steps(focus_steps, "/py", commands)
        self.assertEqual(code, 0)
        self.assertEqual([step["argv"] for step in focus_steps], commands)
        plan = scoped_tests.TestPlan(["server", "connect", "web", "intake"], "r")
        coarse = scoped_tests.coarse_steps(plan, "/py", False)
        coarse_commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_backend", return_value=0):
            with mock.patch.object(scoped_tests, "run_command", return_value=0):
                code = scoped_tests.run_steps(coarse, "/py", coarse_commands)
        self.assertEqual(code, 0)
        self.assertEqual([step["argv"] for step in coarse], coarse_commands)

    def test_report_rejected_with_plan(self):
        self.assertEqual(scoped_tests.main(["--plan", "--report"]), 2)
        missing = Path(tempfile.gettempdir()) / "should-not-exist-784.json"
        self.assertEqual(scoped_tests.main(["--plan", "--json", "--report", str(missing)]), 2)
        self.assertFalse(missing.exists())


class ReportTest(unittest.TestCase):
    def test_passing_run_writes_pass_report(self):
        plan = scoped_tests.TestPlan(["server", "connect"], "r")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(scoped_tests, "run_backend", return_value=0):
                code = scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"],
                                             python="/py", base="b", head="h", report=path)
            self.assertEqual(code, 0)
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], scoped_tests.REPORT_SCHEMA)
        self.assertEqual(payload["base"], "b")
        self.assertEqual(payload["head"], "h")
        self.assertEqual(payload["focus"], ["server/tests/test_live.py"])
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["status"], "pass")
        self.assertTrue(payload["commands"])

    def test_failing_run_writes_fail_and_keeps_code(self):
        plan = scoped_tests.TestPlan(["server", "connect"], "r")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(scoped_tests, "run_backend", return_value=3):
                code = scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"],
                                             python="/py", base="b", head="h", report=path)
            self.assertEqual(code, 3)
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["exit_code"], 3)
        self.assertEqual(payload["status"], "fail")

    def test_report_write_failure_forces_nonzero(self):
        plan = scoped_tests.TestPlan([], "nothing to run")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scoped_tests, "run_backend", return_value=0):
                code = scoped_tests.run_plan(plan, python="/py", base="b", head="h",
                                             report=Path(tmp))
        self.assertEqual(code, 1)

    def test_interrupted_run_is_never_pass(self):
        plan = scoped_tests.TestPlan(["server", "connect"], "r")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(scoped_tests, "run_backend", side_effect=KeyboardInterrupt):
                code = scoped_tests.run_plan(plan, focus=["server/tests/test_live.py"],
                                             python="/py", base="b", head="h", report=path)
            self.assertEqual(code, 130)
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["exit_code"], 130)
        self.assertEqual(payload["status"], "interrupted")

    def test_default_report_path_is_unique_under_rmh(self):
        first = scoped_tests.default_report_path()
        second = scoped_tests.default_report_path()
        self.assertEqual(first.parent, scoped_tests.ROOT / ".rmh")
        self.assertIn(str(os.getpid()), first.name)
        self.assertTrue(first.name.endswith(".json"))
        self.assertNotEqual(first, second)


class ReceiverTriggerTest(unittest.TestCase):
    def test_receiver_selects_backend_and_web(self):
        plan = scoped_tests.plan_for_paths(["server/tests/note_incarnation_receiver.py"])
        self.assertEqual(plan.suites, ["server", "connect", "web"])
        steps = scoped_tests.coarse_steps(plan, "/py", False)
        self.assertEqual(steps[-1]["argv"],
                         [*scoped_tests.WEB_NODE_FLAGS, scoped_tests.WEB_COARSE_GLOB])

    def test_other_server_test_stays_backend_only(self):
        plan = scoped_tests.plan_for_paths(["server/tests/test_live.py"])
        self.assertEqual(plan.suites, ["server", "connect"])


class UnknownBaseCoarseTest(unittest.TestCase):
    def test_unknown_path_coarse_uses_whole_glob(self):
        plan = scoped_tests.plan_for_paths(["some/new/place.py"])
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        steps = scoped_tests.coarse_steps(plan, "/py", False)
        self.assertEqual([step["suite"] for step in steps], ["backend", "web", "intake"])
        self.assertEqual(steps[1]["argv"],
                         [*scoped_tests.WEB_NODE_FLAGS, scoped_tests.WEB_COARSE_GLOB])

    def test_invalid_base_full_mirror_runs_scripts_once_before_backend(self):
        plan = scoped_tests.plan_for_worktree("refs/heads/does-not-exist-xyz-789")
        self.assertEqual(plan.suites, ["server", "connect", "web", "intake"])
        steps = scoped_tests.coarse_steps(plan, "/py", True)
        self.assertEqual([step["suite"] for step in steps],
                         ["scripts", "backend", "web", "web", "web", "web", "intake", "intake", "intake"])
        self.assertEqual(steps[0]["argv"],
                         ["/py", "-m", "pytest", "scripts", "-q", "-p", "no:cacheprovider"])
        self.assertEqual(steps[0]["argv"].count("scripts"), 1)
        coarse = scoped_tests.coarse_steps(plan, "/py", False)
        self.assertEqual(coarse[-2]["argv"],
                         [*scoped_tests.WEB_NODE_FLAGS, scoped_tests.WEB_COARSE_GLOB])


class ScriptsFailurePropagationTest(unittest.TestCase):
    def test_scripts_failure_stops_backend_and_web_with_same_exit(self):
        plan = scoped_tests.TestPlan(["server", "connect", "web", "intake"], "r")
        steps = scoped_tests.coarse_steps(plan, "/py", True)
        commands: list[list[str]] = []
        with mock.patch.object(scoped_tests, "run_scripts", return_value=5) as scripts:
            with mock.patch.object(scoped_tests, "run_backend") as backend:
                with mock.patch.object(scoped_tests, "run_command") as web:
                    code = scoped_tests.run_steps(steps, "/py", commands)
        self.assertEqual(code, 5)
        scripts.assert_called_once()
        backend.assert_not_called()
        web.assert_not_called()
        self.assertEqual(commands, [steps[0]["argv"]])


if __name__ == "__main__":
    unittest.main()
