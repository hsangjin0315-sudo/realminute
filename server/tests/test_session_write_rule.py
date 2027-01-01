from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "realminute"

NO_MEETING_FOLDER = r"context|caption_\w+|intake|mcp_context"
OPENS_WITHOUT_LINKS = r"fileio|minutes_artifacts"
TEST_DOUBLES = r"fake_models"
EXEMPT = re.compile(rf"^({NO_MEETING_FOLDER}|{OPENS_WITHOUT_LINKS}|{TEST_DOUBLES})\.py$")

OUTSIDE_MEETING_FOLDERS = {
    "job.py:_SubmitFileLock.__enter__": 1,
}
REFUSES_LINKS = {
    "recording/backup_merge.py:merge": 1,
    "job.py:SessionLock.acquire": 2,
    "job.py:_write_codex_review_trace": 1,
    "live.py:Room._publish_restore_file": 1,
    "recording/recovery_candidate.py:_remux": 1,
    "recording/device_recovery.py:_copy": 1,
}
PRIVATE_FOLDER = {
    "ai/send.py:run": 5,
    "opencode_check.py:ReadCheck.passes": 2,
    "transcribe.py:_wav_parts": 1,
    "phone_tls.py:identity": 1,
    "recording/recovery_candidate.py:analyze_recovery_candidate": 2,
    "recording/device_recovery.py:stage_candidate": 1,
    "recording/mcp_attempt.py:McpAuthoringAttempt._capture": 1,
    "recording/session.py:RecordingSession._record_gap_recovery_locked": 1,
    "web.py:MeetingsHandlerMixin._meet_upload_key_save_or_fail": 1,
}
OPERATOR_PATH = {
    "purpose_backfill.py:backfill_session": 2,
    "transcribe.py:main": 1,
}
MOVES_ENTRIES = {
    "recording/manager.py:SessionManager.delete_session": 2,
    "recording/manager.py:SessionManager.restore_session": 2,
    "recording/manager.py:SessionManager._rollback_restore": 1,
}
KNOWN = {**OUTSIDE_MEETING_FOLDERS, **REFUSES_LINKS, **PRIVATE_FOLDER, **OPERATOR_PATH, **MOVES_ENTRIES}


TEMP_IN_DATA_FOLDER = {
    "transcribe.py:transcribe_whisper": 1,
    "phone_tls.py:identity": 1,
}
SHARED_TEMP = {**TEMP_IN_DATA_FOLDER}


def _mode(call: ast.Call, position: int):
    for keyword in call.keywords:
        if keyword.arg == "mode":
            return keyword.value
    return call.args[position] if len(call.args) > position else None


def _writes(mode) -> bool:
    if mode is None:
        return False
    if isinstance(mode, ast.Constant):
        return bool(set(str(mode.value)) & set("wax+"))
    return True


def _is_write(call: ast.Call) -> bool:
    function = call.func
    if isinstance(function, ast.Name):
        if function.id == "ZipFile":
            return _writes(_mode(call, 1))
        return function.id == "open" and _writes(_mode(call, 1))
    if not isinstance(function, ast.Attribute):
        return False
    owner = function.value.id if isinstance(function.value, ast.Name) else None
    if function.attr in ("write_text", "write_bytes", "touch"):
        return True
    if owner == "shutil":
        return function.attr in ("copy", "copy2", "copyfile", "copytree", "move")
    if function.attr == "ZipFile":
        return _writes(_mode(call, 1))
    if function.attr != "open":
        return False
    if owner == "os":
        return bool(re.search(r"O_(WRONLY|RDWR|CREAT|APPEND|TRUNC)", ast.unparse(call.args[1])))
    if owner in ("io", "codecs", "gzip", "bz2", "lzma", "wave"):
        return _writes(_mode(call, 1))
    mode = _mode(call, 0)
    if isinstance(mode, (ast.Constant, ast.IfExp)):
        return _writes(mode)
    return mode is not None and "mode" in ast.unparse(mode)


def _functions(tree: ast.Module):
    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                if not isinstance(child, ast.ClassDef):
                    yield name, child
                yield from walk(child, f"{name}.")
            else:
                yield from walk(child, prefix)

    yield from walk(tree, "")


def _sources():
    for path in sorted(SOURCE.rglob("*.py")):
        name = path.relative_to(SOURCE).as_posix()
        if not EXEMPT.match(name):
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def test_only_known_functions_open_files_for_writing():
    found = Counter()
    for name, tree in _sources():
        for function, node in _functions(tree):
            count = sum(isinstance(call, ast.Call) and _is_write(call) for call in ast.walk(node))
            if count:
                found[f"{name}:{function}"] = count
    added = {site: count for site, count in found.items() if count > KNOWN.get(site, 0)}
    assert not added, f"write meeting files through realminute.fileio: {added}"


def test_programs_that_write_files_get_a_private_output_path():
    direct = []
    for name, tree in _sources():
        for function, node in _functions(tree):
            text = ast.unparse(node)
            if re.search(r"'ffmpeg'[^\]]*'-y'|'--plan-out'", text) and "session_output(" not in text:
                direct.append(f"{name}:{function}")
    private = {"transcribe.py:_encode_chunk"}
    assert not set(direct) - private, f"give the program a path from fileio.session_output: {direct}"


def test_output_paths_handed_to_the_transcriber_keep_a_planted_link_visible():
    followed = [name for name, tree in _sources()
                if re.search(r"'--output-(md|json)', str\([^()]*(\([^()]*\))?[^()]*\.resolve\(\)\)", ast.unparse(tree))]
    assert not followed, f"resolve the session folder, not the output file: {followed}"


def test_temporary_folders_say_where_they_go():
    found = Counter()
    for name, tree in _sources():
        for function, node in _functions(tree):
            for call in ast.walk(node):
                if (isinstance(call, ast.Call) and re.search(r"(mkdtemp|TemporaryDirectory|gettempdir)$", ast.unparse(call.func))
                        and not any(keyword.arg == "dir" for keyword in call.keywords)):
                    found[f"{name}:{function}"] += 1
    added = {site: count for site, count in found.items() if count > SHARED_TEMP.get(site, 0)}
    assert not added, f"models can write the shared temporary folder; use fileio.make_private_folder: {added}"
