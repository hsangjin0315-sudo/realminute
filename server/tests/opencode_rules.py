"""How OpenCode decides a request: the last permission rule that matches it, in the order given."""
from __future__ import annotations

import fnmatch
import json


def agents(env: dict) -> dict:
    return json.loads(env["OPENCODE_CONFIG_CONTENT"])["agents"]


def decision(agent: dict, action: str, resource: object = "anything") -> str:
    matched = [rule["effect"] for rule in agent["permissions"]
               if fnmatch.fnmatchcase(action, rule["action"]) and fnmatch.fnmatchcase(str(resource), rule["resource"])]
    return matched[-1] if matched else "ask"
