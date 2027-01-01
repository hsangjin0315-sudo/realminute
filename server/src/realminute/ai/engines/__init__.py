"""One file per registered engine: how to ask it. Starting programs and connecting is `ai.send`'s."""
from __future__ import annotations

from typing import Any, Callable, Mapping, NamedTuple

from ..send import Send
from . import claude, codex, gemini, local, opencode


class Task(NamedTuple):
    system: str
    material: str
    model: str = ""
    env: Mapping[str, str] = {}
    source: Any = None
    company: bool = False
    key: str = ""
    url: str = ""


WRITE = {"claude": claude.write, "codex": codex.write, "opencode": opencode.write,
         "gemini": gemini.write, "local": local.write}


def writer(engine_id: str, **fields) -> Callable[[str, str, Send], str]:
    return lambda system, material, send: WRITE[engine_id](Task(system, material, **fields), send)
