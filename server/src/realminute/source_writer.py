from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from . import authoring_choices, desktop_cli, reference_consent, source_tools
from .ai import catalog, engines, send
from .ai.contract import Use
from .desktop_authoring import AuthoringError
from .text_runner import TextRunner

NO_SEARCH = "사내 자료 검색 없음."


class ToolRun(NamedTuple):
    root: Path
    choice_id: str
    search_consent: Optional[reference_consent.ConsentProof]
    job_id: str = ""
    account_id: Optional[str] = None


def _summary(stats: dict) -> str:
    text = f"자료 검색 {stats.get('searches', 0)}회, 문서 {stats.get('documents', 0)}건."
    if stats.get("connection_failed"):
        text = f"{text} 자료 연결 실패."
    codes = stats.get("warnings") or []
    return " ".join([text, *(said for code, said in source_tools.SEARCH_WARNINGS.items() if code in codes)])


class _Complete:
    def __init__(self, run: ToolRun, use: Use, pc_writer: Optional[Callable] = None):
        self.run, self.tool, self.model = run, use.engine, use.model
        self.pc_writer = pc_writer
        self.note = ""
        self.used_model = use.model

    def _allowed(self) -> bool:
        choice = authoring_choices.resolve(self.run.root, self.run.choice_id, self.run.account_id)
        if self.run.search_consent is None:
            return choice is not None
        return authoring_choices.may_send_sources(self.run.root, choice, self.run.search_consent, [self.tool])

    def _write(self, system: str, material: str, stop: Callable[[], bool], **kw) -> str:
        if self.pc_writer is not None:
            try:
                return self.pc_writer(system, material, stop, **({"company": True, **kw} if kw else {}))
            finally:
                self.used_model = getattr(self.pc_writer, "used_model", "")
        write = engines.writer(self.tool, env=os.environ, model=self.model, company=True, **kw)
        bound = send.Bound(send.permit(self.tool, self._allowed), write, self.model)
        try:
            return bound(system, material, stop)
        finally:
            self.used_model = bound.used_model

    def __call__(self, system: str, material: str, stop: Callable[[], bool]) -> str:
        if stop():
            raise InterruptedError
        if self.run.search_consent is None:
            self.note = NO_SEARCH
            return self._write(system, material, stop)
        if not self._allowed():
            raise AuthoringError("withdrawn")
        ticket = reference_consent.issue_ticket(
            self.run.root, self.run.search_consent, place=self.tool, command=reference_consent.mcp_search_command(),
            job_id=self.run.job_id)
        if ticket is None:
            raise AuthoringError("source_config")
        try:
            if stop():
                raise InterruptedError
            if not self._allowed():
                raise AuthoringError("withdrawn")
            nowhere = reference_consent.tickets_dir(self.run.root) / "no-ticket.json"
            source = desktop_cli.Source(source_tools.server_command(nowhere), source_tools.server_command(ticket))
            answer = self._write(system, material, stop, source=source)
            self.note = _summary(reference_consent.read_stats(ticket))
            return answer
        finally:
            reference_consent.revoke_ticket(ticket)


def runner(choice) -> TextRunner:
    run = choice.tools
    sends = choice.may_send_sourced_text
    if choice.places is not None:
        return TextRunner(_Complete(run, Use(choice.id, ""), choice.complete), sends_sourced_base=sends)
    writer, reviewer = catalog.uses(choice.id)
    return TextRunner(_Complete(run, writer), sends_sourced_base=sends, reviewer=TextRunner(
        _Complete(run, reviewer), sends_sourced_base=sends))
