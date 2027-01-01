# Contributor and agent rules

These rules apply to every person and AI agent who contributes to this repository.

## Data

- Use only synthetic data: the fictional company in `demo/` and addresses at `example.com` or `*.example`.
- Never commit real recordings, transcripts, minutes, mail, documents, templates, or names of real people and organizations. Keep them out of issues, pull requests, and comments too.
- Media and office files belong only in `demo/`, `templates/`, or `fixtures/synthetic/`.
- `data-manifest.txt` lists every allowed data file: everything under `demo/`, `eval/`, `templates/`, and `fixtures/`, plus data-shaped files anywhere (such as `.json`, `.csv`, `.txt`, subtitles, audio, video, images, and office documents). Common config files are excepted. The hooks block a new or changed data file that is not listed.
- Propose new dummy data in its own pull request. A maintainer reviews it and runs `python3 scripts/leak_check.py manifest-update`. Do not edit the manifest yourself.
- Attach screenshots of the demo world to the pull request. Do not commit them.

## Leak guard

Enable the hooks once per clone:

```bash
git config core.hooksPath .githooks
```

The hooks block secrets, real-looking email addresses, unlisted data files, media or office files outside the allowed folders, and files over 5 MB. You can add your own private denylist outside the repository. `scripts/leak-guard.sh` describes it.

- The hooks need Bash 4 or later. The `bash` that ships with macOS is older, so install a newer one.
- Do not use `--no-verify`.
- CI runs the same scan on every commit of a pull request and requires a `Signed-off-by` line (`git commit -s`).
- Changes to `.githooks/`, `scripts/leak-guard.sh`, `scripts/leak_check.py`, or `data-manifest.txt` need maintainer review.
- Commit with a GitHub noreply address. The pre-push hook blocks other real addresses in commit messages, including the one in `Signed-off-by`.

## Set up and test

You need Python 3.11 or later, Node.js 22 or later, `ffmpeg`, `ffprobe`, and a POSIX shell. From the repository root:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install './connect[dev]' './server[dev,connector-mcp,hwpx,phone-link]'
(cd apps/web && npm ci)
(cd apps/intake && npm ci)
```

Run focused tests while you work:

```bash
python3 scripts/scoped_tests.py --plan   # show what would run
python3 scripts/scoped_tests.py --focus server/tests/test_repo_rules.py --focus apps/web/src/lib/live-core.test.ts
python3 scripts/scoped_tests.py          # run the suites your change affects
```

Before you ask for review, run everything:

```bash
(cd apps/web && npx playwright install --with-deps chromium)   # once
python3 scripts/scoped_tests.py --full
```

A focused run does not prove that dependent suites pass. Report what you ran and what failed.

## Rules for changes

- Improve the product, not the tests that measure it. Do not edit an existing test or baseline to make a change pass. When behavior changes on purpose, say why in the pull request.
- Tests must not call paid APIs or read real data.
- Do not commit API keys or print them in logs.
- Write code, identifiers, and commit messages in English.
- Write text that users see in Korean first. An English version is not required.
- Before you change a screen or any message that users see, read the [design principles](docs/design-principles.md).
- Comments explain why. They do not narrate behavior or history.
- Work on a branch and open a pull request. A maintainer merges it.

## Rules and what enforces them

| Rule | Enforced by |
|---|---|
| Comments and docstrings name no task numbers | `server/tests/test_repo_rules.py`, `apps/web/src/lib/repo-rules.test.ts` |
| Comments do not narrate behavior or history | Review |
| After an `await`, meeting screens write through `meetingScope` from `apps/web/src/lib/store.ts` or check the meeting first | `apps/web/src/lib/repo-rules.test.ts` |
| Web tests drive behavior and do not read product source as text | `apps/web/src/lib/repo-rules.test.ts` |
| Request numbers go through `realminute.fields` | `server/tests/test_repo_rules.py` |
| Web product code asks through `askConfirm` from `apps/web/src/lib/confirm.ts`, not a browser dialog | `apps/web/src/lib/repo-rules.test.ts` |
| Shown text uses no word from the retired-words table in `docs/design-principles.md` | `server/tests/test_repo_rules.py`, `apps/web/src/lib/repo-rules.test.ts` |
| A top notice that can be closed names the room it points to | TypeScript (`GlobalItem` in `apps/web/src/features/past/GlobalNotices.tsx`) |
| A notice shows in the UI its kind names and has one home, per `docs/design-principles.md` | Review |
| State files are written through `realminute.fileio` | Review |
| Recursive deletes stay inside their root and do not follow links | Review |
| Only synthetic data | `.githooks/`, `scripts/leak_check.py`, `data-manifest.txt`, review |

The automated checks freeze existing occurrences per file and fail when a file adds more. An exception needs a maintainer's approval and goes on the offending line:

```
repo-rule-allow: <task-ref|unguarded-write|source-read|hand-number|browser-dialog|retired-word|raw-fetch> until=YYYY-MM-DD by=<approver> reason=<reason>
```
