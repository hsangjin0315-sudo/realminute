"""The Python interface an adapter implements. `server.build_server` turns it into MCP tools.

Implement the four required methods. Implement any optional method to expose that tool;
methods left out (or set to None) are not registered, so clients can see from the tool
list what the knowledge base supports.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from .spec import (
    Document,
    Project,
    ProjectList,
    SearchResult,
)


class NotFound(LookupError):
    """An id that does not exist. The server reports it as a tool error."""


class InvalidInput(ValueError):
    """Arguments that are well-typed but unusable (bad date, empty query ...)."""


@runtime_checkable
class Adapter(Protocol):
    def search(self, query: str, limit: int = 8, project_id: str | None = None) -> SearchResult: ...

    def get_document(self, id: str) -> Document: ...

    def list_projects(self) -> ProjectList: ...

    def get_project(self, id: str) -> Project: ...
