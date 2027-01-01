from __future__ import annotations

from typing import NamedTuple

from realminute import access


def _groups(approved, current):
    if access.GUEST_GROUP in approved or access.GUEST_GROUP in current:
        return [access.GUEST_GROUP]
    return sorted(set(approved).intersection(current))


class Approval(NamedTuple):
    target: str
    version: int
    groups: list[str]
    meetings: dict[str, list]
    inputs: list[str]

    @classmethod
    def read(cls, data):
        if not isinstance(data, dict) or set(data) != set(cls._fields):
            raise ValueError("invalid phone approval")
        grant = cls(**data)
        if not (isinstance(grant.target, str) and grant.target
                and type(grant.version) is int and grant.version > 0
                and isinstance(grant.groups, list) and all(isinstance(g, str) for g in grant.groups)
                and isinstance(grant.inputs, list) and all(isinstance(s, str) for s in grant.inputs)
                and isinstance(grant.meetings, dict)
                and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                        and access.VIEW <= pair[0] <= access.MANAGE and isinstance(pair[1], bool)
                        for pair in grant.meetings.values())):
            raise ValueError("invalid phone approval")
        return grant

    @classmethod
    def capture(cls, manager, who, private, admin_group, previous=None):
        from realminute import web

        groups = who["groups"] if previous is None else _groups(previous.groups, who["groups"])
        who = {**who, "groups": groups}
        version = who["session_version"] if previous is None else previous.version
        meetings = {}
        if access.GUEST_GROUP not in groups:
            root = manager.base_dir
            projects, inactive = access.read_projects(root), web._inactive_accounts()
            for row in manager.list_sessions(include_chunk_index=False) + manager.list_trash():
                sid = row["session_id"]
                if sid in private or row.get("backup_of") or (previous and sid not in previous.meetings):
                    continue
                grants = access.read_grants(root, sid)
                facts = access.judged_facts(row, grants, projects, inactive)
                lead = row.get("owner"), row.get("prepared_by")
                level = access.level(who, *lead, grants, admin=admin_group in groups, **facts)
                if level < access.VIEW:
                    continue
                listen = access.may_listen(who, *lead, grants, admin=admin_group in groups, **facts)
                if previous:
                    limit, heard = previous.meetings[sid]
                    level, listen = min(limit, level), heard and listen
                meetings[sid] = [level, listen]
        return cls(who["id"], version, groups, meetings, [])

    def identity(self, who, private):
        return {**who, "groups": _groups(self.groups, who["groups"]), "kept_here": private}

    def limit(self, sid):
        if sid in self.inputs:
            return access.MANAGE, True
        return self.meetings.get(sid, (access.NONE, False))
