from __future__ import annotations

import ast
import datetime
import io
import re
import tokenize
from collections import Counter
from pathlib import Path

from realminute.ai import catalog

ROOT = Path(__file__).resolve().parents[2]
ALLOW = re.compile(r"repo-rule-allow: (?P<rule>[\w-]+) until=(?P<until>\d{4}-\d\d-\d\d) by=\S+ reason=\S.*")
TASK_REF = re.compile(r"(?<![\w/&#-])#\d{2,5}\b|\b(?:issue|PR)\s+#?\d{2,5}\b|이슈\s*#?\d{2,5}\b")

TASK_REF_SCOPE = ("server/src", "server/tests", "connect/src", "connect/tests", "scripts")
HAND_NUMBER_SCOPE = ("server/src",)
RETIRED_WORD_SCOPE = ("server/src",)
PRINCIPLES = ROOT / "docs/design-principles.md"
RETIRED_WORDS = re.compile(r"<!-- retired-words -->\n(.*?)<!-- /retired-words -->", re.S)
HAND_NUMBER_HELPER = Path("server/src/realminute/fields.py")
MODEL_NAME_HOME = Path("server/src/realminute/ai")
ORDINARY_WORDS = {"local", "none"}
MODEL_NAMES = frozenset({*catalog.ENGINES, *catalog.PROVIDERS, *catalog.CHOICES} - ORDINARY_WORDS)

TASK_REF_BASELINE: dict[str, int] = {
    "connect/src/realminute_connect/adapters/markdown_folder.py": 4,
    "connect/tests/conftest.py": 1,
    "connect/tests/test_bare_folder_link_636.py": 1,
    "connect/tests/test_glossary_share_310.py": 1,
    "connect/tests/test_glossary_share_310_blockers.py": 1,
    "connect/tests/test_glossary_share_310_review.py": 1,
    "connect/tests/test_glossary_share_310_status.py": 1,
    "connect/tests/test_markdown_empty_heading_587.py": 1,
    "connect/tests/test_markdown_filename_date_585.py": 1,
    "connect/tests/test_markdown_freshness_523.py": 1,
    "connect/tests/test_markdown_int_date_530.py": 1,
    "connect/tests/test_markdown_publish_refresh_526.py": 1,
    "connect/tests/test_markdown_publish_repair_522.py": 1,
    "connect/tests/test_markdown_publish_repair_retry_522.py": 1,
    "connect/tests/test_markdown_publish_subdir_537.py": 1,
    "connect/tests/test_markdown_refresh_523.py": 1,
    "connect/tests/test_markdown_tags_469.py": 1,
    "connect/tests/test_markdown_title_heading_584.py": 1,
    "connect/tests/test_markdown_unreadable_608.py": 1,
    "connect/tests/test_project_truncation_538.py": 1,
    "scripts/merge_gate.py": 1,
    "scripts/test_merge_gate.py": 1,
    "server/src/realminute/context.py": 5,
    "server/src/realminute/intake.py": 2,
    "server/src/realminute/job.py": 22,
    "server/src/realminute/live.py": 3,
    "server/src/realminute/publish.py": 3,
    "server/src/realminute/recording/audio.py": 3,
    "server/src/realminute/recording/backup_merge.py": 2,
    "server/src/realminute/recording/backups.py": 2,
    "server/src/realminute/recording/config.py": 6,
    "server/src/realminute/recording/inputs.py": 9,
    "server/src/realminute/recording/manager.py": 20,
    "server/src/realminute/recording/pipeline.py": 5,
    "server/src/realminute/recording/server.py": 34,
    "server/src/realminute/recording/session.py": 50,
    "server/src/realminute/recording/transcribing.py": 2,
    "server/src/realminute/transcribe.py": 9,
    "server/src/realminute/web.py": 40,
    "server/tests/conftest.py": 1,
    "server/tests/note_incarnation_receiver.py": 2,
    "server/tests/test_atomic_inputs_691.py": 1,
    "server/tests/test_attachment_cache_579.py": 1,
    "server/tests/test_attachment_cache_newline_579.py": 1,
    "server/tests/test_attachment_cache_version_579.py": 1,
    "server/tests/test_backup_merge_319.py": 2,
    "server/tests/test_backup_recording.py": 1,
    "server/tests/test_bundle_torn_base_691.py": 1,
    "server/tests/test_chunk_after_autostop_damaged_465.py": 1,
    "server/tests/test_entity_guide_skip_637.py": 1,
    "server/tests/test_gap_cause_467.py": 1,
    "server/tests/test_glossary_answer_192.py": 1,
    "server/tests/test_glossary_kinds_310.py": 1,
    "server/tests/test_glossary_lint_192.py": 1,
    "server/tests/test_glossary_lock_192.py": 1,
    "server/tests/test_glossary_project_562.py": 1,
    "server/tests/test_glossary_review_192.py": 1,
    "server/tests/test_intake.py": 1,
    "server/tests/test_issue322.py": 1,
    "server/tests/test_job.py": 16,
    "server/tests/test_job_home_clause_610.py": 1,
    "server/tests/test_job_server_runner.py": 2,
    "server/tests/test_language_fallback_218.py": 1,
    "server/tests/test_language_mismatch_218.py": 1,
    "server/tests/test_late_chunk_after_confirmation.py": 1,
    "server/tests/test_live.py": 4,
    "server/tests/test_live_delete_evict_578.py": 1,
    "server/tests/test_live_memo_trash_582.py": 1,
    "server/tests/test_manual_stop_duration_cap_606.py": 1,
    "server/tests/test_manual_stop_paused_cap_606.py": 1,
    "server/tests/test_mic_events_552.py": 1,
    "server/tests/test_mic_events_followup_552.py": 1,
    "server/tests/test_minutes_recovery_519.py": 1,
    "server/tests/test_photos_live_598.py": 1,
    "server/tests/test_photos_order_598.py": 1,
    "server/tests/test_preparing_choices_381.py": 1,
    "server/tests/test_preparing_defaults_381b.py": 1,
    "server/tests/test_preparing_mapping_decode_381.py": 1,
    "server/tests/test_preview_render_428.py": 1,
    "server/tests/test_publish.py": 12,
    "server/tests/test_recording.py": 61,
    "server/tests/test_recovery_guide_589.py": 1,
    "server/tests/test_restart_transcribe_retry_508.py": 2,
    "server/tests/test_restart_transcribe_retry_508_review.py": 1,
    "server/tests/test_restore_broadcast_597.py": 1,
    "server/tests/test_review_runner_default_450.py": 1,
    "server/tests/test_session_write_guard.py": 2,
    "server/tests/test_sessions_payload_556.py": 1,
    "server/tests/test_skill_rereg_628.py": 1,
    "server/tests/test_speaker_mapping_clear_100.py": 1,
    "server/tests/test_speaker_names_100.py": 1,
    "server/tests/test_sse_status_517.py": 1,
    "server/tests/test_sse_status_race_517.py": 1,
    "server/tests/test_stall_delivery_626.py": 1,
    "server/tests/test_stall_notify_626.py": 1,
    "server/tests/test_stall_presence_lock_626.py": 1,
    "server/tests/test_stop_own_audio_unused_475.py": 1,
    "server/tests/test_stop_own_audio_unused_http_475.py": 1,
    "server/tests/test_transcribe.py": 2,
    "server/tests/test_transcribe_cp949_528.py": 1,
    "server/tests/test_trash_collision_629.py": 1,
    "server/tests/test_trash_restore_order_629.py": 1,
    "server/tests/test_trash_search_536.py": 1,
    "server/tests/test_user_edit_filter_309.py": 1,
    "server/tests/test_user_edit_glossary_309.py": 3,
    "server/tests/test_version_recovery_477.py": 1,
    "server/tests/test_version_recovery_stale_477.py": 1,
    "server/tests/test_web.py": 49,
    "server/tests/test_web_full_list_slim_576.py": 1,
    "server/tests/test_weekly_plan_cp949_478.py": 1,
    "server/tests/test_weekly_plan_pptx_514.py": 1,
}

HAND_NUMBER_BASELINE: dict[str, int] = {
    "server/src/realminute/recording/audio.py": 8,
    "server/src/realminute/recording/backup_merge.py": 1,
    "server/src/realminute/recording/manager.py": 2,
    "server/src/realminute/recording/session.py": 1,
    "server/src/realminute/web.py": 2,
}


def allowed(line: str, rule: str, today: datetime.date | None = None) -> bool:
    match = ALLOW.search(line)
    if not match or match["rule"] != rule:
        return False
    try:
        return datetime.date.fromisoformat(match["until"]) >= (today or datetime.date.today())
    except ValueError:
        return False


def task_ref_lines(source: str) -> list[int]:
    found: set[int] = set()
    lines = source.split("\n")

    def note(start: int, text: str) -> None:
        for offset, part in enumerate(text.split("\n")):
            if TASK_REF.search(part) and not allowed(lines[start + offset - 1], "task-ref"):
                found.add(start + offset)

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            note(token.start[0], token.string)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                note(first.lineno, source_of(lines, first))
    return sorted(found)


def source_of(lines: list[str], node: ast.AST) -> str:
    return "\n".join(lines[node.lineno - 1:node.end_lineno])


def _numeric_type(node: ast.AST) -> bool:
    names = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(isinstance(item, ast.Name) and item.id in ("int", "float") for item in names)


def _isinstance_of(node: ast.AST) -> tuple[str, ast.AST] | None:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        node = node.operand
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance" and len(node.args) == 2:
        return ast.dump(node.args[0]), node.args[1]
    return None


def hand_number_lines(source: str) -> list[int]:
    found: set[int] = set()
    lines = source.split("\n")

    def note(node: ast.AST) -> None:
        if not allowed(lines[node.lineno - 1], "hand-number"):
            found.add(node.lineno)

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "math" and node.func.attr == "isfinite":
            note(node)
        if isinstance(node, ast.BoolOp):
            checks = [check for check in map(_isinstance_of, node.values) if check]
            for subject, kind in checks:
                if isinstance(kind, ast.Name) and kind.id == "bool" \
                        and any(other == subject and _numeric_type(other_kind) for other, other_kind in checks):
                    note(node)
    return sorted(found)


RETIRED_WORD_BASELINE: dict[str, int] = {
    "server/src/realminute/intake.py": 7,
    "server/src/realminute/web.py": 1,
}


def retired_words(principles: str) -> list[str]:
    table = RETIRED_WORDS.search(principles)
    rows = table[1].split("\n")[2:] if table else []
    return [cells[1].strip() for cells in (row.split("|") for row in rows) if len(cells) > 1 and cells[1].strip()]


def retired_word_lines(source: str, words: list[str]) -> list[int]:
    found: set[int] = set()
    lines = source.split("\n")
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body
        and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docstrings:
            continue
        for word in words:
            if word not in node.value:
                continue
            span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
            for number in [n for n in span if word in lines[n - 1]] or [node.lineno]:
                if not allowed(lines[number - 1], "retired-word"):
                    found.add(number)
    return sorted(found)


def model_name_lines(source: str) -> list[int]:
    lines = source.split("\n")
    return sorted({node.lineno for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in MODEL_NAMES
                   and not allowed(lines[node.lineno - 1], "model-name")})


MODEL_NAME_BASELINE: dict[str, int] = {
    "server/src/realminute/authoring_choices.py": 4,
    "server/src/realminute/caption_translate.py": 2,
    "server/src/realminute/desktop_cli.py": 19,
    "server/src/realminute/fake_models.py": 1,
    "server/src/realminute/job.py": 15,
    "server/src/realminute/press.py": 1,
    "server/src/realminute/recording/pipeline.py": 1,
    "server/src/realminute/recording/recovery_candidate.py": 1,
    "server/src/realminute/recording/server.py": 3,
    "server/src/realminute/recording/session.py": 1,
    "server/src/realminute/solo_setup.py": 5,
    "server/src/realminute/text_runner.py": 1,
    "server/src/realminute/transcribe.py": 1,
    "server/src/realminute/web.py": 1,
}


# `run` starts a program without a Permit; it is for the login and tool checks that carry no meeting text.
TRANSPORTS = ("subprocess", "urllib.request", "http.client", "socket", "google.cloud",
              "realminute.ai.send.run", "ai.send.run", "send.run")
TRANSPORT_HOME = Path("server/src/realminute/ai/send.py")
TRANSPORT_BASELINE: dict[str, int] = {
    f"server/src/realminute/{name}.py": count for name, count in {
        "caption_google": 3, "caption_translate": 16, "data_backup": 4, "desktop_ai": 3, "desktop_cli": 1,
        "desktop_database": 2,
        "failure_cause": 3, "fileio": 2, "intake": 6, "job": 40, "live": 5, "mcp_stdio_guard": 2,
        "media_process": 8, "model_guard": 3, "phone_discovery": 9, "purpose_backfill": 2, "recording/audio": 6,
        "recording/backup_merge": 3, "recording/recovery_candidate": 4, "recording/server": 4,
        "recording/session": 7, "recording/transcribing": 10, "solo": 2, "solo_accounts": 5, "source_tools": 2,
        "teamserver": 2, "transcribe": 30, "web": 4,
    }.items()
}


def transport_lines(source: str) -> list[int]:
    found: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            names = [f"{node.value.id}.{node.attr}"]
        else:
            continue
        if any(name == banned or name.startswith(f"{banned}.") for name in names for banned in TRANSPORTS):
            found.add(node.lineno)
    return sorted(found)


def ratchet(scope: tuple[str, ...], baseline: dict[str, int], scan, skip: tuple[Path, ...] = ()) -> tuple[Counter, list[str]]:
    counts: Counter = Counter()
    over: list[str] = []
    for top in scope:
        for path in sorted((ROOT / top).rglob("*.py")):
            relative = path.relative_to(ROOT)
            if relative in skip:
                continue
            lines = scan(path.read_text(encoding="utf-8-sig"))
            if lines:
                counts[relative.as_posix()] = len(lines)
            if len(lines) > baseline.get(relative.as_posix(), 0):
                over.append(f"{relative.as_posix()}: lines {lines}")
    return counts, over


def test_comments_and_docstrings_do_not_add_task_numbers():
    _, over = ratchet(TASK_REF_SCOPE, TASK_REF_BASELINE, task_ref_lines, (Path(__file__).resolve().relative_to(ROOT),))
    assert not over, (
        "A comment or docstring names a task number. Delete the number and state the constraint, "
        "or link the external issue by full URL.\n" + "\n".join(over)
    )


def test_request_numbers_go_through_the_shared_checks():
    _, over = ratchet(HAND_NUMBER_SCOPE, HAND_NUMBER_BASELINE, hand_number_lines, (HAND_NUMBER_HELPER,))
    assert not over, (
        "Hand-written number validation found. Use realminute.fields.is_finite_number or "
        "realminute.fields.is_whole_number.\n" + "\n".join(over)
    )


def test_shown_text_does_not_use_a_word_the_owner_retired():
    words = retired_words(PRINCIPLES.read_text(encoding="utf-8"))
    assert words, "docs/design-principles.md lost its retired-words table."
    _, over = ratchet(RETIRED_WORD_SCOPE, RETIRED_WORD_BASELINE, lambda source: retired_word_lines(source, words))
    assert not over, (
        "A string uses a retired word. The table under 「정한 말」 in docs/design-principles.md "
        "names the word to use instead.\n" + "\n".join(over)
    )


def test_model_names_stay_in_the_ai_registry():
    skip = tuple(path.relative_to(ROOT) for path in (ROOT / MODEL_NAME_HOME).rglob("*.py")
                 if path.name == "catalog.py" or path.parent.name == "engines")
    _, over = ratchet(("server/src",), MODEL_NAME_BASELINE, model_name_lines, skip)
    assert not over, (
        "A model name is written outside the registry. Read it from realminute.ai.catalog, or add the model "
        "there and in ai/engines/.\n" + "\n".join(over)
    )


def test_screen_and_server_ban_the_same_model_names():
    web = (ROOT / "apps/web/src/lib/repo-rules.ts").read_text(encoding="utf-8")
    listed = re.search(r"const MODEL_NAMES = \[(.*?)\];", web)[1]
    assert set(re.findall(r'"([^"]+)"', listed)) == MODEL_NAMES


def test_model_names_are_found_in_whole_strings_only():
    source = 'a = "opus"\nb = {"codex": 1}\nc = "opus is slow"  # "gemini"\nd = "local"\n'
    assert model_name_lines(source) == [1, 2]


def test_retired_words_are_found_in_strings_only():
    words = retired_words(
        "x\n<!-- retired-words -->\n| 쓰지 않는 말 | 대신 쓰는 말 |\n| --- | --- |\n"
        "| 신호 끊김 | 녹음 업로드 끊김 |\n<!-- /retired-words -->\n"
    )
    assert words == ["신호 끊김"]
    source = (
        'def f(n):\n'
        '    """신호 끊김 시간."""\n'
        '    # 신호 끊김\n'
        '    a = "녹음 신호 끊김"\n'
        '    return f"{n}초째 신호 끊김"\n'
    )
    assert retired_word_lines(source, words) == [4, 5]


def test_task_numbers_are_found_in_comments_and_docstrings_only():
    source = '"""Fix for #123."""\n# see issue 456\nvalue = "#789"\n# https://example.com/issues/123\n# colour #fff\n'
    assert task_ref_lines(source) == [1, 2]


def test_an_expired_or_unattributed_allowance_does_not_count():
    assert allowed("x  # repo-rule-allow: task-ref until=2999-01-01 by=owner reason=vendor tracker", "task-ref")
    assert not allowed("x  # repo-rule-allow: task-ref until=2000-01-01 by=owner reason=vendor tracker", "task-ref")
    assert not allowed("x  # repo-rule-allow: task-ref until=2999-01-01 reason=vendor tracker", "task-ref")
    assert not allowed("x  # repo-rule-allow: hand-number until=2999-01-01 by=owner reason=vendor tracker", "task-ref")
    assert not allowed("x  # repo-rule-allow: task-ref until=2999-02-30 by=owner reason=vendor tracker", "task-ref")


def test_hand_number_checks_are_found():
    source = (
        "import math\n"
        "def f(v, flag):\n"
        "    if isinstance(v, bool) or not isinstance(v, int):\n"
        "        return 1\n"
        "    if not isinstance(flag, bool) or isinstance(v, str):\n"
        "        return 2\n"
        "    return math.isfinite(v)\n"
    )
    assert hand_number_lines(source) == [3, 7]


def test_only_the_send_layer_starts_programs_or_opens_connections():
    _, over = ratchet(("server/src",), TRANSPORT_BASELINE, transport_lines, (TRANSPORT_HOME,))
    assert not over, (
        "A program is started or a connection is opened outside realminute.ai.send. Send through "
        "realminute.ai.send, which rechecks cancel, off and consent.\n" + "\n".join(over)
    )


def test_transport_use_is_found_however_it_is_imported():
    source = ("import subprocess\nfrom urllib import request\nimport urllib.parse\n"
              "from google.cloud import speech\nsubprocess.run([])\nhttp.client.HTTPConnection\n"
              "from .ai.send import run\nsend.run([])\n")
    assert transport_lines(source) == [1, 2, 4, 5, 6, 7, 8]
