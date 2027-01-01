from __future__ import annotations

import json
from pathlib import Path

from realminute import access
from realminute.fileio import atomic_write_text

RUNNING, DONE, UNDOING, UNDONE = "running", "done", "undoing", "undone"
_STATE_WORDS = {RUNNING: "진행 중", DONE: "완료", UNDOING: "되돌리는 중", UNDONE: "되돌림"}
_AFTER = ["fixed", access.COMMON_PROJECT_ID]
_KEYS = ("project_source", "project_id")


class Refused(Exception):
    pass


def _journal_path(root: Path) -> Path:
    return root / "_access" / "migration.json"


def _load(root: Path) -> dict | None:
    try:
        text = _journal_path(root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        journal = json.loads(text)
        if journal["state"] not in _STATE_WORDS:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Refused("이전 기록 파일(_access/migration.json)을 읽지 못했습니다") from None
    return journal


def _save(root: Path, journal: dict, state: str) -> None:
    journal["state"] = state
    atomic_write_text(_journal_path(root), json.dumps(journal, ensure_ascii=False), refuse_symlink=True)


def state(root: Path) -> str:
    journal = _load(root)
    return _STATE_WORDS[journal["state"]] if journal else ""


def _meetings(root: Path, *, reject_damaged: bool = True) -> tuple[dict, list[str]]:
    found, unreadable = {}, []
    for path in access.meeting_files(root):
        try:
            meta = access.read_meeting(path, reject_damaged=reject_damaged)
            found[path.parent.relative_to(root).as_posix()] = (path, meta)
        except (OSError, ValueError, RecursionError, AttributeError):
            unreadable.append(access.shown_name(path.parent.name))
    return found, sorted(unreadable)


def _session_id(path: Path, meta: dict) -> str:
    folder = path.parent
    sid = folder.name.rsplit("__", 1)[0] if folder.parent.name == "_trash" else folder.name
    return str(meta.get("session_id") or sid)


def _values(meta: dict) -> list:
    return [meta.get(key) for key in _KEYS]


def _locate(found: dict, chosen: dict, where: str, expected: list) -> tuple:
    sid = chosen[where]["session_id"]
    if where in found and _session_id(*found[where]) == sid:
        return found[where]
    moved = [(path, meta) for place, (path, meta) in found.items()
             if place not in chosen and _session_id(path, meta) == sid and _values(meta) == expected]
    return moved[0] if len(moved) == 1 else (None, None)


def _unowned(meta: dict) -> bool:
    prepared_by = meta.get("prepared_by")
    lead = (prepared_by.get("id") if isinstance(prepared_by, dict) else None) or meta.get("owner") or ""
    return not meta.get("handed_to") and lead in access.LEGACY_OWNERS


def _missing(projects: dict, meta: dict) -> bool:
    return access.project_of(projects, meta.get("project_source"), meta.get("project_id")) is None


def _stop_on_unreadable(unreadable: list[str], confirmed: int | None) -> None:
    if not unreadable and confirmed not in (None, 0):
        raise Refused("읽지 못하는 회의는 0건입니다. --confirm-unreadable 옵션을 빼고 다시 실행하세요.")
    if unreadable and confirmed != len(unreadable):
        raise Refused("\n".join([
            f"읽지 못하는 회의가 {len(unreadable)}건 있어 이전을 끝내지 않았습니다.", *(f"  {name}" for name in unreadable),
            "회의를 고친 뒤 다시 실행하세요. 확인했고 --orphan-owner 계정만 보게 두려면 "
            f"--confirm-unreadable {len(unreadable)} 를 더해 실행하세요"]))


def _check_meetings(found: dict, unreadable: list[str], confirmed: int | None, manager: str) -> None:
    unowned = sum(_unowned(meta) for _, meta in found.values())
    if (unreadable or unowned) and (not isinstance(manager, str) or manager in access.LEGACY_OWNERS):
        raise Refused(f"정보가 손상된 회의 {len(unreadable)}건, 주인 없는 회의 {unowned}건이 있습니다. "
                      "--orphan-owner 로 이 회의들을 관리할 계정을 적으세요")
    _stop_on_unreadable(unreadable, confirmed)


def _plan(projects: dict, found: dict, accounts: list[str], project_ids: list[str], orphan_owner: str) -> dict:
    accounts = sorted(set(accounts))
    if not accounts or any(uid in access.LEGACY_OWNERS for uid in accounts):
        raise Refused("--account 로 기존 계정 id를 모두 적으세요")
    known = projects.get("projects", {})
    if not project_ids and not set(known) - {access.COMMON_PROJECT_ID}:
        raise Refused("--project 로 이 서버의 프로젝트 id를 모두 적으세요. 빠진 프로젝트의 회의는 「공용」이 됩니다")
    targets = sorted({*known, *project_ids, access.COMMON_PROJECT_ID} - {""})
    ownerless, ownerless_meetings = set(), set()
    for path, meta in found.values():
        lead = access.lead_of(meta)
        if not meta.get("handed_to") and isinstance(lead, str) and lead and lead not in accounts:
            ownerless.add(lead)
            ownerless_meetings.add(access.ownerless_key(_session_id(path, meta), meta.get("created_at"), lead))
        history = meta.get("project_history")
        for past in history if isinstance(history, list) else []:
            if isinstance(past, dict) and isinstance(past.get("id"), str) and past["id"] not in targets:
                targets.append(past["id"])
    after = {"projects": {pid: known.get(pid, {}) for pid in targets}}
    added = {}
    skipped = 0
    for pid in targets:
        entry = known.get(pid, {})
        out = [uid for uid in accounts if uid in entry.get("removed", {})]
        skipped += len(out)
        added[pid] = [uid for uid in accounts if uid not in entry.get("members", []) and uid not in out]
    return {
        "accounts": len(accounts), "account_ids": accounts, "added": added, "skipped_removed": skipped,
        "orphan_owner": "" if projects.get("orphan_owner") else orphan_owner,
        "ownerless": sorted(ownerless - set(projects.get("ownerless", []))),
        "ownerless_meetings": sorted(ownerless_meetings - set(projects.get("ownerless_meetings", []))),
        "meetings": {where: {"session_id": _session_id(path, meta), "before": _values(meta)}
                     for where, (path, meta) in found.items()
                     if _missing(after, meta) and not access.unassigned_state(meta.get("handed_to"))},
    }


def _write_meeting(path: Path, meta: dict, values: list) -> None:
    for key, value in zip(_KEYS, values):
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
    atomic_write_text(path, json.dumps(meta, ensure_ascii=False, indent=2), refuse_symlink=True)


def _apply(root: Path, journal: dict, confirmed: int | None) -> str:
    def add_members(data: dict) -> None:
        for pid, uids in journal["added"].items():
            entry = data["projects"].setdefault(pid, {})
            members = entry.setdefault("members", [])
            members += [uid for uid in uids if uid not in members and uid not in entry.get("removed", {})]
        if journal["orphan_owner"] and not data.get("orphan_owner"):
            data["orphan_owner"] = journal["orphan_owner"]
        for key in ("ownerless", "ownerless_meetings"):
            data[key] = sorted({*data.get(key, []), *journal.get(key, [])})

    access.change_projects(root, add_members)
    found, _ = _meetings(root)
    for where, item in journal["meetings"].items():
        path, meta = _locate(found, journal["meetings"], where, item["before"])
        if path is not None and _values(meta) == item["before"]:
            _write_meeting(path, meta, _AFTER)
    found, unreadable = _meetings(root)
    projects = access.read_projects(root)
    if projects is None:
        raise Refused("projects.json을 읽지 못했습니다")
    lost = sum(_missing(projects, meta) for _, meta in found.values())
    _check_meetings(found, unreadable, confirmed, projects.get("orphan_owner", ""))
    _save(root, journal, DONE)
    grants = [access.read_grants(root, _session_id(path, meta)) for path, meta in found.values()]
    bad_grants = grants.count(None)
    blocked = sum(any(isinstance(g, dict) and g.get("role") == "none" for g in entry or []) for entry in grants)
    return "\n".join([
        f"회의 {len(found) + len(unreadable)}건 (휴지통 포함)",
        f"「공용」으로 옮긴 회의: {len(journal['meetings'])}",
        f"편집 구성원으로 넣은 계정: {journal['accounts']} (프로젝트 {len(journal['added'])}곳)",
        f"프로젝트에서 빠진 기록이 있어 다시 넣지 않음: {journal['skipped_removed']}",
        f"프로젝트를 못 찾는 회의: {lost}",
        f"주인 계정이 없어 구성원이 함께 관리할 주인: {len(journal.get('ownerless', []))}",
        f"계정별 차단이 남은 회의: {blocked}",
        f"권한 파일을 읽지 못한 회의: {bad_grants}",
        f"읽지 못한 회의: {len(unreadable)}", *(f"  {name}" for name in unreadable),
    ])


def migrate(root: Path, accounts: list[str], project_ids: list[str], *, orphan_owner: str = "",
            redo: bool = False, confirmed: int | None = None) -> str:
    journal = _load(root)
    if journal is not None:
        if journal["state"] == DONE:
            return "이미 이전했습니다. 아무것도 바꾸지 않았습니다."
        if journal["state"] == UNDOING:
            raise Refused("되돌리기가 끝나지 않았습니다. undo를 다시 실행하세요")
        if journal["state"] == UNDONE and not redo:
            raise Refused("되돌린 이전입니다. 그 뒤 만든 비공개 회의까지 「공용」이 됩니다. 확인했으면 --redo")
    projects = access.read_projects(root)
    if projects is None:
        raise Refused("projects.json을 읽지 못했습니다")
    resuming = journal is not None and journal["state"] == RUNNING
    if resuming:
        accounts = journal.get("account_ids", accounts)
    if orphan_owner and orphan_owner not in accounts:
        raise Refused("--orphan-owner 는 --account 에 적은 계정이어야 합니다")
    manager = projects.get("orphan_owner") or (journal["orphan_owner"] if resuming else "")
    if manager and orphan_owner and manager != orphan_owner:
        raise Refused("이미 지정된 관리자가 있습니다. --orphan-owner 계정을 확인하세요.")
    found, unreadable = _meetings(root)
    _check_meetings(found, unreadable, confirmed, manager or orphan_owner)
    if not resuming:
        journal = _plan(projects, found, accounts, project_ids, orphan_owner)
        _save(root, journal, RUNNING)
    elif orphan_owner and not manager:
        journal["orphan_owner"] = orphan_owner
        _save(root, journal, RUNNING)
    prefix = "중단된 이전을 처음 정한 대상 그대로 이어서 마쳤습니다.\n" if resuming else ""
    return prefix + _apply(root, journal, confirmed)


def undo(root: Path) -> str:
    journal = _load(root)
    if journal is None:
        raise Refused("이전한 기록이 없습니다")
    if journal["state"] == UNDONE:
        return "이미 되돌렸습니다."
    _save(root, journal, UNDOING)
    found, _ = _meetings(root, reject_damaged=False)
    restored = moved = 0
    for where, item in journal["meetings"].items():
        before = item["before"]
        path, meta = _locate(found, journal["meetings"], where, _AFTER)
        if path is None:
            continue
        now = _values(meta)
        if now == _AFTER:
            _write_meeting(path, meta, before)
            restored += 1
        elif now != before:
            moved += 1

    def remove_members(data: dict) -> None:
        for pid, uids in journal["added"].items():
            entry = data["projects"].get(pid)
            if entry is not None:
                entry["members"] = [uid for uid in entry.get("members", []) if uid not in uids]
        if journal["orphan_owner"] and data.get("orphan_owner") == journal["orphan_owner"]:
            del data["orphan_owner"]
        for key in ("ownerless", "ownerless_meetings"):
            added = set(journal.get(key, []))
            data[key] = [value for value in data.get(key, []) if value not in added]

    access.change_projects(root, remove_members)
    _save(root, journal, UNDONE)
    return f"되돌린 회의: {restored}\n그 뒤 옮겨서 그대로 둔 회의: {moved}"
