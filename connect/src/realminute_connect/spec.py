from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

SPEC_VERSION = "1.0"

REQUIRED_TOOLS = ("search", "get_document", "list_projects", "get_project")
OPTIONAL_TOOLS = ("find_context_by_date", "vocabulary", "vocabulary_learn", "publish_minutes")
WRITE_TOOLS = ("vocabulary_learn", "publish_minutes")

# Limits every adapter must respect so a writer's context window stays predictable.
MAX_SEARCH_LIMIT = 50
MAX_SNIPPET_CHARS = 500
MAX_DOCUMENT_CHARS = 200_000
MAX_REFERENCE_DOCUMENTS = 21
MAX_PAST_MINUTES = 10

VocabularyKind = Literal["person", "organization", "project", "place", "term",
                         "인물", "기관", "국가·지역", "사업", "용어"]


class SearchHit(TypedDict, total=False):
    id: str            # required — opaque document id, resolvable with get_document
    title: str         # required
    snippet: str       # required — at most MAX_SNIPPET_CHARS
    score: float       # required — higher is better; hits are sorted by score, descending
    source: str        # optional — human-readable origin ("wiki", "mail", "minutes" ...)
    project_id: str    # optional
    group: str         # optional — the folder or category the hit belongs to


class SearchResult(TypedDict):
    hits: list[SearchHit]
    warning: NotRequired[Literal["indexing", "semantic_unavailable", "source_unreachable"]]


class Document(TypedDict, total=False):
    id: str            # required
    title: str         # required
    content: str       # required — Markdown, at most MAX_DOCUMENT_CHARS
    source: str
    date: str          # ISO date (YYYY-MM-DD) when known
    metadata: dict[str, Any]


class ProjectRef(TypedDict, total=False):
    id: str            # required
    name: str          # required
    status: str


class ProjectList(TypedDict):
    projects: list[ProjectRef]


class Project(TypedDict, total=False):
    id: str                          # required
    name: str                        # required
    summary: str
    reference_documents: list[str]  # required — document ids, most important first (capped)
    past_minutes: list[str]         # required — document ids, newest first (capped)
    reference_documents_total: int  # full count before the cap
    past_minutes_total: int         # full count before the cap
    truncated: bool                 # True when either list was capped


class ContextDocument(TypedDict, total=False):
    id: str            # required
    title: str         # required
    date: str          # required — ISO date
    kind: str          # e.g. "weekly-plan", "minutes", "report"


class ContextResult(TypedDict):
    documents: list[ContextDocument]
    warning: NotRequired[Literal["source_unreachable"]]


class VocabularyEntry(TypedDict, total=False):
    canonical: str            # required — the spelling minutes should use
    kind: VocabularyKind      # required
    aliases: list[str]        # other correct spellings (abbreviations, other scripts)
    misheard: list[str]       # known transcription errors that mean this entry
    project_ids: list[str]


class VocabularyResult(TypedDict):
    entries: list[VocabularyEntry]


class LearnResult(TypedDict):
    accepted: int
    rejected: list[dict[str, str]]   # {"canonical": ..., "reason": ...}


class PublishResult(TypedDict):
    id: str   # document id of the published minutes, resolvable with get_document


TOOL_DESCRIPTIONS = {
    "search": "Search the knowledge base. Returns hits sorted by score with short snippets and opaque document ids.",
    "get_document": "Return one document's Markdown content by its opaque id. Unknown ids are an error.",
    "list_projects": "List the projects (or other work units) meetings can belong to.",
    "get_project": "Return a project's reference documents and past minutes (newest first) as document ids. Lists are capped; totals and a truncated flag say when material was cut short.",
    "find_context_by_date": "Return documents tied to the week of a date, such as that week's plan. Optional kind filter.",
    "vocabulary": "Return proper nouns with canonical spellings, aliases and known mishearings, for transcription and writing.",
    "vocabulary_learn": "Add or update vocabulary entries learned from user answers or edits.",
    "publish_minutes": "Publish finished minutes back to the knowledge base so later searches find them.",
}
