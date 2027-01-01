#!/usr/bin/env python3
"""Check the commits of a pull request: leak guard and DCO sign-off."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

DEPENDABOT = "dependabot[bot]"
REMOTE_WITHOUT_TRACKING_REFS = "pull-request"


def git(*args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, env=env,
                          encoding="utf-8", errors="replace").stdout


def squashed_commit_including_merge_content(base: str, head: str) -> str:
    identity = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
                for key, value in (("NAME", "ci"), ("EMAIL", "ci@example.com"))}
    merge_base = git("merge-base", base, head).strip()
    return git("commit-tree", f"{head}^{{tree}}", "-p", merge_base, "-m", "net change",
               env={**os.environ, **identity}).strip()


def leak_scan(base: str, head: str) -> bool:
    commits = (head, squashed_commit_including_merge_content(base, head))
    refs = "".join(f"refs/heads/pr {sha} refs/heads/base {base}\n" for sha in commits)
    hook = ["bash", ".githooks/pre-push", REMOTE_WITHOUT_TRACKING_REFS]
    return subprocess.run(hook, input=refs, text=True).returncode == 0


def unsigned_commits(base: str, head: str, author: str) -> list[str]:
    fields = git("log", "-z", "--no-merges",
                 "--format=%H%x00%ae%x00%ce%x00%(trailers:key=Signed-off-by,valueonly,separator=%x1f)",
                 f"{base}..{head}").rstrip("\n").split("\0")
    unsigned = []
    for sha, author_email, committer_email, trailers in zip(*[iter(fields)] * 4):
        # Dependabot signs off with a support address that differs from its commit address.
        if author == DEPENDABOT and author_email.endswith(f"+{DEPENDABOT}@users.noreply.github.com"):
            continue
        signed = {value.rpartition("<")[2].strip().rstrip(">").lower() for value in trailers.split("\x1f")}
        if not signed & {author_email.lower(), committer_email.lower()}:
            unsigned.append(sha)
    return unsigned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--author", default="", help="login of the pull request author")
    args = parser.parse_args(argv)
    ok = leak_scan(args.base, args.head)
    sys.stdout.flush()
    if Path("scripts/export_public.py").exists():
        print("DCO check skipped: private source repository")
    else:
        for sha in unsigned_commits(args.base, args.head, args.author):
            print(f"DCO: commit {sha[:12]} has no Signed-off-by line for its author or committer "
                  "(see CONTRIBUTING.md)")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
