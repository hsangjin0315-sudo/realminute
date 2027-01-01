from __future__ import annotations

import os
import shlex
import sys
from collections import Counter
from typing import Any, Callable, TextIO


_PREFIX = "[authoring-permission]"
_TOOLS = frozenset({
    "edit", "external_directory", "glob", "grep", "patch", "question", "read", "shell", "skill",
    "subagent", "webfetch", "websearch", "write",
})
_COMMANDS = frozenset({
    "awk", "bash", "cat", "cp", "curl", "find", "git", "grep", "head", "jq", "ls",
    "mkdir", "mv", "node", "pwd", "python", "python3", "rg", "rm", "sed", "sh", "sort",
    "tail", "uniq", "wc", "wget",
})
_CONTEXT_OPERATIONS = frozenset({"search", "weekly-plan", "bridge"})
_CONTEXT_SUBCOMMANDS = {
    "project": {"list", "resolve", "other"},
    "glossary": {"diff", "hints", "learn", "lint", "list", "seed", "terms", "user-import", "other"},
}
_GIT_OPERATIONS = frozenset({
    "add", "clone", "commit", "diff", "log", "ls-files", "push", "rev-parse", "show", "status",
})
_FIELDS = {
    "source": {"server", "engine"},
    "role": {"writer", "reviewer", "unknown"},
    "stage": {"initial", "continuation", "question_reply", "unknown"},
    "tool": _TOOLS | {"unknown"},
    "command": _COMMANDS | {"context_cli", "unknown", "none"},
    "operation": _GIT_OPERATIONS | _CONTEXT_OPERATIONS | {"other", "none"} | {
        f"{operation}_{subcommand}"
        for operation, subcommands in _CONTEXT_SUBCOMMANDS.items()
        for subcommand in subcommands
    },
    "reason": {
        "auto_permission_disabled", "cli_configuration", "command_size", "context_arguments",
        "invalid_argv", "invalid_request", "missing_command", "outside_context_cli",
        "session_path_scope", "shell_syntax", "tool_error", "tool_policy",
    },
    "reply": {"confirmed", "unconfirmed", "none"},
}
_MAX_LINE = len(_PREFIX) + sum(len(key) + 2 + max(map(len, values)) for key, values in _FIELDS.items()) + 1


def _shell_labels(command: Any, context_cli: Callable[[], str]) -> tuple[str, str]:
    if not isinstance(command, str) or len(command) > 4096:
        return "unknown", "none"
    try:
        argv = shlex.split(command)
    except ValueError:
        return "unknown", "none"
    if not argv:
        return "unknown", "none"
    try:
        prefix = shlex.split(context_cli())
    except ValueError:
        prefix = []
    if prefix and argv[:len(prefix)] == prefix:
        args = argv[len(prefix):]
        operation = args[0] if args else "other"
        if operation in _CONTEXT_SUBCOMMANDS:
            subcommand = args[1] if len(args) > 1 else "other"
            if subcommand not in _CONTEXT_SUBCOMMANDS[operation]:
                subcommand = "other"
            return "context_cli", f"{operation}_{subcommand}"
        if operation in _CONTEXT_OPERATIONS:
            return "context_cli", operation
        return "context_cli", "other"
    program = os.path.basename(argv[0])
    if program == "git" and len(argv) > 1 and argv[1] in _GIT_OPERATIONS:
        return program, argv[1]
    return (program if program in _COMMANDS else "unknown"), "none"


def _format_record(values: tuple[str, ...]) -> str:
    fields = " ".join(f"{key}={value}" for key, value in zip(_FIELDS, values))
    return f"{_PREFIX} {fields}"


def record(
    source: str, role: str, stage: str, tool: Any, reason: str,
    *, context_cli: Callable[[], str], command: Any = None, reply: str = "none",
) -> None:
    try:
        tool = tool if isinstance(tool, str) and tool in _TOOLS else "unknown"
        family, operation = _shell_labels(command, context_cli) if tool == "shell" else ("none", "none")
        values = source, role, stage, tool, family, operation, reason, reply
        if all(value in allowed for value, allowed in zip(values, _FIELDS.values())):
            sys.stderr.write(_format_record(values) + "\n")
            sys.stderr.flush()
    except Exception:
        pass


def _count_records(stream: TextIO) -> Counter[tuple[str, ...]]:
    counts: Counter[tuple[str, ...]] = Counter()
    while line := stream.readline(_MAX_LINE + 1):
        if not line.endswith("\n"):
            while line and not line.endswith("\n"):
                line = stream.readline(_MAX_LINE + 1)
            continue
        prefix, *fields = line[:-1].split(" ")
        if prefix != _PREFIX or len(fields) != len(_FIELDS):
            continue
        values = []
        for (key, allowed), field in zip(_FIELDS.items(), fields):
            name, _, value = field.partition("=")
            if name != key or value not in allowed:
                break
            values.append(value)
        else:
            counts[tuple(values)] += 1
    return counts


def main() -> None:
    counts = _count_records(sys.stdin)
    for values, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        print(f"{count:7d} {_format_record(values)}")


if __name__ == "__main__":
    main()
