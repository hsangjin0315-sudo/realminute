#!/usr/bin/env python3
"""Changed-scope inner loop with focused test steps.

| Changed path | Scope |
|---|---|
| server/src/**, server/tests/** (not conftest.py) | server + connect |
| server/tests/note_incarnation_receiver.py | server + connect + web (pytest filename rules miss it; web integration drives it) |
| connect/src/**, connect/tests/** (not conftest.py) | server + connect |
| apps/web/src/**, apps/web/tests/** | web |
| apps/intake/src/**, apps/intake/tests/** | intake |
| docs-only | none |
| config/conftest/unknown/invalid base | full |

An explicit --focus runs only its named targets in deterministic serial
steps (backend, then scripts, then web); dependent suites are not covered.
--focus accepts server/tests and connect/tests .py targets (pytest node IDs
allowed), scripts/test_*.py targets, and apps/web .test.ts files (run with
the canonical node --test flags at concurrency 1). Ordinary scoped web runs
use the same flags over the whole coarse glob (WEB_COARSE_GLOB, including
WEB_INTEGRATION_TESTS) at concurrency 1; npm test stays the fast tier that
excludes the slow receiver integration. Clean install and build stay in the
harness gate and --full. The coarse plan is the
fallback when impact is uncertain. --plan --json prints the execution plan
without running tests; --report writes an attributable run report (default
is a unique file under .rmh/). Only the harness gate proves a change.
Edits under apps/web that only need one area still use --focus on the exact
file; the gate runs the full tier (npm run test:full) over fast plus
integration in one Node invocation, after scripts pytest and backend pytest.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_SUITES = ("server", "connect")
FULL_SUITES = ("server", "connect", "web", "intake")

CODE_PREFIXES = (
    "server/src/",
    "server/tests/",
    "connect/src/",
    "connect/tests/",
    "apps/web/src/",
    "apps/web/tests/",
    "apps/intake/src/",
    "apps/intake/tests/",
)
DOCS_EXCLUDED_PREFIXES = (
    ".agents/",
    ".githooks/",
    ".github/",
    "eval/",
    "scripts/",
    "demo/",
    "templates/",
    "fixtures/",
)
DOC_SUFFIXES = (".md", ".rst")
DOC_NAMES = ("LICENSE", "NOTICE", "README")
BACKEND_FOCUS_ROOTS = ("server/tests/", "connect/tests/")
SCRIPTS_FOCUS_ROOT = "scripts/"
WEB_FOCUS_ROOT = "apps/web/"
WEB_NODE_FLAGS = ["node", "--test", "--experimental-strip-types", "--no-warnings",
                  "--test-concurrency=1"]
WEB_TEST_SUFFIX = ".test.ts"
WEB_COARSE_GLOB = "src/**/*.test.ts"
WEB_INTEGRATION_TESTS = ("src/features/past/note-incarnation.test.ts",)
WEB_FULL_NPM_SCRIPT = ["npm", "run", "test:full"]
RECEIVER_TRIGGER = "server/tests/note_incarnation_receiver.py"
PLAN_SCHEMA = "scoped-tests-plan/1"
REPORT_SCHEMA = "scoped-tests-report/1"
MISSING_EXECUTABLE = 127


@dataclass
class TestPlan:
    suites: list[str] = field(default_factory=list)
    reason: str = ""


def _is_ignored(path: str) -> bool:
    if path.endswith(".pyc"):
        return True
    return any(seg in (".audit", ".rmh", ".venv", "__pycache__", "node_modules", "dist", "build")
               for seg in path.split("/"))


def _is_docs_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name == "AGENTS.md":
        return False
    if path.startswith(DOCS_EXCLUDED_PREFIXES):
        return False
    if path.startswith("docs/") or "/" not in path:
        return name in DOC_NAMES or path.endswith(DOC_SUFFIXES)
    if path in ("server/README.md", "connect/README.md", "apps/web/README.md"):
        return True
    return path.endswith(DOC_SUFFIXES)


def _is_code_path(path: str) -> bool:
    if Path(path).name in ("conftest.py", "AGENTS.md"):
        return False
    return path.startswith(CODE_PREFIXES)


def plan_for_paths(paths: list[str]) -> TestPlan:
    relevant = [p for p in paths if p and not _is_ignored(p)]
    if not relevant:
        return TestPlan([], "only ignored scratch changes")
    if all(_is_docs_path(p) for p in relevant):
        return TestPlan([], "docs-only change")
    if all(_is_code_path(p) or _is_docs_path(p) for p in relevant):
        suites: list[str] = []
        if any(p.startswith("server/") or p.startswith("connect/") for p in relevant):
            suites.extend(BACKEND_SUITES)
        if any(p.startswith("apps/web/") for p in relevant):
            suites.append("web")
        if any(p.startswith("apps/intake/") for p in relevant):
            suites.append("intake")
        if RECEIVER_TRIGGER in relevant and "web" not in suites:
            suites.append("web")
        return TestPlan(suites, f"changed scopes cover {'+'.join(suites)}")
    return TestPlan(list(FULL_SUITES), "config/shared/unknown paths, widened to full")


_STATUS_RE = re.compile(r"[ADMTUXB]|[RC]\d{1,3}")


def _parse_name_status_z(output: str) -> tuple[list[str] | None, str]:
    if output == "":
        return [], ""
    if not output.endswith("\0"):
        return None, "malformed git output: missing final NUL, widened to full"
    tokens = output.split("\0")[:-1]
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not _STATUS_RE.fullmatch(status):
            return None, f"malformed git status {status!r}, widened to full"
        if status[0] in ("R", "C") and int(status[1:]) > 100:
            return None, f"malformed git status {status!r}, widened to full"
        renamed = status[0] in ("R", "C")
        need = 3 if renamed else 2
        if i + need > len(tokens) or not tokens[i + 1] or (renamed and not tokens[i + 2]):
            return None, "malformed git output, widened to full"
        paths.append(tokens[i + 1])
        if renamed:
            paths.append(tokens[i + 2])
        i += need
    return paths, ""


def _parse_untracked_z(output: str) -> tuple[list[str] | None, str]:
    if output == "":
        return [], ""
    if not output.endswith("\0"):
        return None, "malformed git output: truncated untracked stream, widened to full"
    paths = output.split("\0")[:-1]
    if any(not p for p in paths):
        return None, "malformed git output, widened to full"
    return paths, ""


def _run_git(args: list[str], cwd: Path) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        return None, f"git unavailable ({exc}), widened to full"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        line = detail[0][:120] if detail else f"exit {proc.returncode}"
        return None, f"git {' '.join(args[:2])} failed ({line}), widened to full"
    return proc, ""


def collect_changed_paths(base: str, cwd: Path = ROOT) -> tuple[list[str], str]:
    if not base or base.startswith("-"):
        return [], f"invalid git base {base!r}, widened to full"
    verify, error = _run_git(["rev-parse", "--verify", base], cwd)
    if verify is None:
        return [], f"invalid git base {base!r}, widened to full"
    commands = [
        ["diff", "--cached", "--name-status", "-z", "--"],
        ["diff", "--name-status", "-z", "--"],
        ["diff", "--name-status", "-z", f"{base}...HEAD", "--"],
    ]
    found: list[str] = []
    for cmd in commands:
        proc, error = _run_git(cmd, cwd)
        if proc is None:
            return [], error
        paths, error = _parse_name_status_z(proc.stdout)
        if paths is None:
            return [], error
        found.extend(paths)
    untracked, error = _run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd)
    if untracked is None:
        return [], error
    untracked_paths, error = _parse_untracked_z(untracked.stdout)
    if untracked_paths is None:
        return [], error
    found.extend(untracked_paths)
    seen: dict[str, None] = {}
    for path in found:
        seen.setdefault(path)
    return list(seen), ""


def plan_for_worktree(base: str, force_full: bool = False, cwd: Path = ROOT) -> TestPlan:
    if force_full:
        return TestPlan(list(FULL_SUITES), "explicit --full, mirrors checks locally")
    paths, error = collect_changed_paths(base, cwd)
    if error:
        return TestPlan(list(FULL_SUITES), error)
    if not paths:
        return TestPlan(list(FULL_SUITES), "no comparable changes found, widened to full")
    return plan_for_paths(paths)


def _focus_kind(filepart: str) -> str:
    if filepart.startswith(BACKEND_FOCUS_ROOTS) and filepart.endswith(".py"):
        return "backend"
    if filepart.startswith(SCRIPTS_FOCUS_ROOT):
        name = filepart.rsplit("/", 1)[-1]
        if name.startswith("test_") and name.endswith(".py"):
            return "scripts"
        return ""
    if filepart.startswith(WEB_FOCUS_ROOT) and filepart.endswith(WEB_TEST_SUFFIX):
        return "web"
    return ""


def validate_focus(targets: list[str]) -> tuple[list[str] | None, str]:
    clean: list[str] = []
    for target in targets:
        parts = target.split("/")
        if not target or target.startswith(("-", "/", ".")) or ".." in parts:
            return None, f"invalid focus target {target!r}"
        filepart = target.split("::")[0]
        kind = _focus_kind(filepart)
        if not kind:
            return None, f"invalid focus target {target!r}"
        if kind == "web" and "::" in target:
            return None, f"invalid focus target {target!r}"
        if "::" in target and any(not node for node in target.split("::")[1:]):
            return None, f"invalid focus target {target!r}"
        if Path(filepart).name == "conftest.py":
            return None, f"invalid focus target {target!r}: shared test infra"
        try:
            resolved = (ROOT / filepart).resolve()
            resolved.relative_to(ROOT.resolve())
        except (OSError, ValueError):
            return None, f"invalid focus target {target!r}"
        if not resolved.is_file():
            return None, f"unknown focus target {target!r}"
        clean.append(target)
    return clean, ""


def group_focus(targets: list[str]) -> list[tuple[str, list[str]]]:
    groups: dict[str, list[str]] = {"backend": [], "scripts": [], "web": []}
    for target in targets:
        kind = _focus_kind(target.split("::")[0])
        if kind:
            groups[kind].append(target)
    return [(kind, groups[kind]) for kind in ("backend", "scripts", "web") if groups[kind]]


def format_plan(plan: TestPlan) -> str:
    suites = "+".join(plan.suites) if plan.suites else "none"
    return f"suites: {suites} | reason: {plan.reason}"


def backend_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = "server/src:connect/src"
    return env


def run_command(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env)
    except FileNotFoundError as exc:
        print(f"missing executable: {exc.filename}")
        return MISSING_EXECUTABLE
    except OSError as exc:
        print(f"cannot run {' '.join(argv[:2])}: {exc}")
        return MISSING_EXECUTABLE
    return proc.returncode


def run_backend(targets: list[str], python: str) -> int:
    cmd = [python, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider"]
    return run_command(cmd, cwd=ROOT, env=backend_env())


def run_scripts(targets: list[str], python: str) -> int:
    cmd = [python, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider"]
    return run_command(cmd, cwd=ROOT)


def focus_steps(targets: list[str], python: str) -> list[dict]:
    steps: list[dict] = []
    for kind, names in group_focus(targets):
        if kind == "backend":
            steps.append({"suite": "backend",
                          "argv": [python, "-m", "pytest", *names, "-q", "-p", "no:cacheprovider"],
                          "cwd": ".", "targets": list(names)})
        elif kind == "scripts":
            steps.append({"suite": "scripts",
                          "argv": [python, "-m", "pytest", *names, "-q", "-p", "no:cacheprovider"],
                          "cwd": ".", "targets": list(names)})
        elif kind == "web":
            rel = [name[len(WEB_FOCUS_ROOT):] for name in names]
            steps.append({"suite": "web",
                          "argv": [*WEB_NODE_FLAGS, *rel],
                          "cwd": "apps/web", "targets": list(names)})
    return steps


def web_fast_files(cwd: Path = ROOT / "apps" / "web") -> list[str]:
    files = sorted(str(p.relative_to(cwd)) for p in cwd.glob(WEB_COARSE_GLOB) if p.is_file())
    return [f for f in files if f not in WEB_INTEGRATION_TESTS]


def coarse_steps(plan: TestPlan, python: str, full: bool) -> list[dict]:
    steps: list[dict] = []
    if full:
        steps.append({"suite": "scripts",
                      "argv": [python, "-m", "pytest", "scripts",
                               "-q", "-p", "no:cacheprovider"],
                      "cwd": ".", "targets": ["scripts"]})
    if "server" in plan.suites or "connect" in plan.suites:
        steps.append({"suite": "backend",
                      "argv": [python, "-m", "pytest", "server/tests", "connect/tests",
                               "-q", "-p", "no:cacheprovider"],
                      "cwd": ".", "targets": ["server/tests", "connect/tests"]})
    if "web" in plan.suites:
        if full:
            steps.append({"suite": "web",
                          "argv": ["npm", "ci", "--no-audit", "--no-fund", "--log-level=error"],
                          "cwd": "apps/web", "targets": ["install"]})
            steps.append({"suite": "web",
                          "argv": list(WEB_FULL_NPM_SCRIPT),
                          "cwd": "apps/web", "targets": ["test:full"]})
            steps.append({"suite": "web",
                          "argv": ["npm", "run", "build"],
                          "cwd": "apps/web", "targets": ["build"]})
            steps.append({"suite": "web",
                          "argv": ["npm", "run", "test:browser:built"],
                          "cwd": "apps/web", "targets": ["test:browser:built"]})
        else:
            steps.append({"suite": "web",
                          "argv": [*WEB_NODE_FLAGS, WEB_COARSE_GLOB],
                          "cwd": "apps/web", "targets": [WEB_COARSE_GLOB]})
    if "intake" in plan.suites:
        if full:
            steps.append({"suite": "intake",
                          "argv": ["npm", "ci", "--no-audit", "--no-fund", "--log-level=error"],
                          "cwd": "apps/intake", "targets": ["install"]})
            steps.append({"suite": "intake",
                          "argv": ["npm", "run", "typecheck"],
                          "cwd": "apps/intake", "targets": ["typecheck"]})
        steps.append({"suite": "intake",
                      "argv": ["npm", "test"],
                      "cwd": "apps/intake", "targets": ["test"]})
    return steps


def plan_payload(plan: TestPlan, focus: list[str] | None, base: str, head: str,
                 python: str, full: bool) -> dict:
    if focus:
        steps = focus_steps(focus, python)
    elif plan.suites:
        steps = coarse_steps(plan, python, full)
    else:
        steps = []
    return {
        "schema": PLAN_SCHEMA,
        "base": base,
        "head": head,
        "suites": list(plan.suites),
        "reason": plan.reason,
        "focus": list(focus) if focus else [],
        "steps": steps,
    }


def current_head(cwd: Path = ROOT) -> str:
    proc, _ = _run_git(["rev-parse", "HEAD"], cwd)
    if proc is None:
        return ""
    return proc.stdout.strip()


def default_report_path() -> Path:
    return ROOT / ".rmh" / f"scoped-report-{os.getpid()}-{time.time_ns()}.json"


def write_report(path: Path, payload: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"cannot write report {path}: {exc}")
        return False
    print(f"report: {path}")
    return True


def run_steps(steps: list[dict], python: str, commands: list[list[str]]) -> int:
    for step in steps:
        commands.append(step["argv"])
        if step["suite"] == "backend":
            code = run_backend(step["targets"], python)
        elif step["suite"] == "scripts":
            code = run_scripts(step["targets"], python)
        elif step["suite"] in ("web", "intake"):
            code = run_command(step["argv"], cwd=ROOT / step["cwd"])
        else:
            print(f"unknown step suite {step['suite']!r}")
            return 2
        if code != 0:
            return code
    return 0


def run_plan(plan: TestPlan, focus: list[str] | None = None, python: str = sys.executable,
             full: bool = False, base: str = "", head: str = "",
             report: Path | None = None) -> int:
    if focus and full:
        print("do not combine --focus with --full")
        return 2
    interrupted = False
    commands: list[list[str]] = []
    try:
        if focus:
            steps = focus_steps(focus, python)
            print(f"{format_plan(plan)} | focus: {' '.join(focus)} "
                  "(inner loop only; dependent suites not covered)")
            code = run_steps(steps, python, commands)
        elif not plan.suites:
            print(format_plan(plan))
            print("nothing to run")
            code = 0
        else:
            steps = coarse_steps(plan, python, full)
            if "server" in plan.suites or "connect" in plan.suites:
                print(f"{format_plan(plan)} | backend: server/tests connect/tests")
            if "web" in plan.suites and not full:
                print("web: node --test whole glob at concurrency 1 (install/build stay in the harness gate and --full; npm test stays fast-only)")
            code = run_steps(steps, python, commands)
    except KeyboardInterrupt:
        print("interrupted")
        interrupted = True
        code = 130
    if report is not None:
        status = "pass" if code == 0 else ("interrupted" if interrupted else "fail")
        payload = {
            "schema": REPORT_SCHEMA,
            "base": base,
            "head": head or current_head(),
            "suites": list(plan.suites),
            "reason": plan.reason,
            "focus": list(focus) if focus else [],
            "commands": commands,
            "exit_code": code,
            "status": status,
        }
        if not write_report(report, payload):
            return 1 if code == 0 else code
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--focus", action="append", default=[])
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")
    parser.add_argument("--json", action="store_true",
                        help="with --plan, print the machine-readable execution plan")
    parser.add_argument("--report", nargs="?", const="auto", default=None, metavar="PATH",
                        help="write an attributable run report (default: unique file under .rmh/)")
    args = parser.parse_args(argv)
    focus: list[str] | None = None
    if args.focus and args.full:
        print("do not combine --focus with --full")
        return 2
    if args.focus:
        focus, error = validate_focus(args.focus)
        if focus is None:
            print(error)
            return 2
    plan = plan_for_worktree(args.base, force_full=args.full)
    if args.plan:
        if args.report is not None:
            print("do not combine --report with --plan")
            return 2
        if args.json:
            print(json.dumps(plan_payload(plan, focus, args.base, current_head(),
                                          args.python, args.full), indent=2))
        else:
            line = format_plan(plan)
            if focus:
                line += (f" | focus: {' '.join(focus)} "
                         "(inner loop only; dependent suites not covered)")
            print(line)
        return 0
    report_path: Path | None = None
    if args.report is not None:
        report_path = default_report_path() if args.report == "auto" else Path(args.report)
    return run_plan(plan, focus=focus, python=args.python, full=args.full,
                    base=args.base, head=current_head(), report=report_path)


if __name__ == "__main__":
    sys.exit(main())
