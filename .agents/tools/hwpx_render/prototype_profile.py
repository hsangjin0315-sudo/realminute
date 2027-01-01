"""Template profile loading and selector resolution."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hwpx_render.template_inventory import TemplateCandidate, TemplateInventory


class ProfileResolutionError(ValueError):
    def __init__(self, message: str, candidates: list[TemplateCandidate] | None = None):
        super().__init__(message)
        self.candidates = candidates or []


@dataclass
class PrototypeSpec:
    id: str
    role: str
    selector: dict[str, Any]
    maps_from: list[str] = field(default_factory=list)
    priority: int = 0
    required: bool = False
    transforms: list[str] = field(default_factory=list)
    char_override: str | None = None


@dataclass
class ResolvedTarget:
    spec: PrototypeSpec
    candidate: TemplateCandidate

    @property
    def candidate_id(self) -> str:
        return self.candidate.candidate_id


@dataclass
class ResolvedProfile:
    title_target: ResolvedTarget | None
    prototypes: dict[str, ResolvedTarget]


@dataclass
class TemplateProfile:
    template_id: str
    version: int
    title_target: PrototypeSpec
    prototypes: list[PrototypeSpec]
    fallbacks: dict[str, list[str]] = field(default_factory=dict)

    def resolve(self, inventory: TemplateInventory) -> ResolvedProfile:
        try:
            title = ResolvedTarget(self.title_target, select_candidate(self.title_target, inventory))
        except ProfileResolutionError:
            if self.title_target.required:
                raise
            title = None
        resolved: dict[str, ResolvedTarget] = {}
        for spec in self.prototypes:
            try:
                candidate = select_candidate(spec, inventory)
            except ProfileResolutionError:
                if spec.required:
                    raise
                continue
            resolved[spec.id] = ResolvedTarget(spec, candidate)
        return ResolvedProfile(title_target=title, prototypes=resolved)

    def prototype_ids_for(self, semantic_key: str) -> list[str]:
        direct = [
            spec.id
            for spec in sorted(self.prototypes, key=lambda item: item.priority, reverse=True)
            if semantic_key in spec.maps_from
        ]
        return direct + list(self.fallbacks.get(semantic_key, []))


def _spec_from_dict(data: dict[str, Any], default_id: str = "") -> PrototypeSpec:
    return PrototypeSpec(
        id=data.get("id", default_id),
        role=data["role"],
        selector=dict(data.get("selector", {})),
        maps_from=list(data.get("maps_from", [])),
        priority=int(data.get("priority", 0)),
        required=bool(data.get("required", False)),
        transforms=list(data.get("transforms", [])),
        char_override=data.get("char_override"),
    )


def load_profile(path: Path) -> TemplateProfile:
    data = json.loads(path.read_text(encoding="utf-8"))
    return TemplateProfile(
        template_id=data["template_id"],
        version=int(data.get("version", 1)),
        title_target=_spec_from_dict(data["title_target"], "title_box"),
        prototypes=[_spec_from_dict(item) for item in data.get("prototypes", [])],
        fallbacks={key: list(value) for key, value in data.get("fallbacks", {}).items()},
    )


def _contains_or_equals(actual: str, expected: str) -> bool:
    return expected in actual


def _matches_forbid(candidate: TemplateCandidate, forbidden: list[str]) -> bool:
    for tag in forbidden:
        if tag == "tbl" and candidate.has_tbl:
            return True
        if tag == "fieldBegin" and candidate.has_fieldBegin:
            return True
        if tag == "fieldEnd" and candidate.has_fieldEnd:
            return True
        if tag == "bookmark" and candidate.has_bookmark:
            return True
        if tag == "ctrl" and candidate.has_ctrl:
            return True
    return False


def candidate_summary(candidate: TemplateCandidate) -> str:
    return (
        f"{candidate.candidate_id} "
        f"kind={candidate.kind} "
        f"para={candidate.paraPrIDRef or '-'} "
        f"style={candidate.styleIDRef or '-'} "
        f"pageBreak={candidate.pageBreak or '0'} "
        f"prev=({candidate.previous_paraPrIDRef or '-'}/{candidate.previous_styleIDRef or '-'}) "
        f"next=({candidate.next_paraPrIDRef or '-'}/{candidate.next_styleIDRef or '-'}) "
        f"beforeFirstPageBreak={candidate.before_first_page_break} "
        f"rows={candidate.rows} "
        f"cols={candidate.columns} "
        f"headers={candidate.header_texts!r} "
        f"sample={candidate.sample_text!r}"
    )


def _candidate_pool(spec: PrototypeSpec, inventory: TemplateInventory) -> list[TemplateCandidate]:
    container = spec.selector.get("container")
    if container == "table" or spec.role == "title_box":
        return [candidate for candidate in inventory.candidates if candidate.kind == "table"]
    if container == "paragraph" or spec.role == "paragraph":
        return [candidate for candidate in inventory.candidates if candidate.kind == "paragraph"]
    if spec.role in {"table", "paragraph", "picture"}:
        return [candidate for candidate in inventory.candidates if candidate.kind == spec.role]
    return list(inventory.candidates)


def matches_selector(candidate: TemplateCandidate, selector: dict[str, Any], role: str) -> bool:
    container = selector.get("container")
    if container == "table" and candidate.kind != "table":
        return False
    if container == "paragraph" and candidate.kind != "paragraph":
        return False
    if container is None and role in {"paragraph", "table", "picture"} and candidate.kind != role:
        return False

    for attr in ("paraPrIDRef", "styleIDRef", "pageBreak"):
        if attr in selector and str(selector[attr]) != getattr(candidate, attr):
            return False
    for attr in (
        "previous_paraPrIDRef",
        "previous_styleIDRef",
        "previous_pageBreak",
        "next_paraPrIDRef",
        "next_styleIDRef",
        "next_pageBreak",
    ):
        if attr in selector and str(selector[attr]) != getattr(candidate, attr):
            return False
    for attr in ("previous_text_nodes", "next_text_nodes"):
        if attr in selector and int(selector[attr]) != getattr(candidate, attr):
            return False
    for attr in ("before_first_page_break", "after_first_page_break"):
        if attr in selector and bool(selector[attr]) != getattr(candidate, attr):
            return False
    if "charPrIDRef" in selector and str(selector["charPrIDRef"]) not in candidate.charPrIDRefs:
        return False
    if "columns" in selector and int(selector["columns"]) != candidate.columns:
        return False
    if "min_columns" in selector and candidate.columns < int(selector["min_columns"]):
        return False
    if "min_rows" in selector and candidate.rows < int(selector["min_rows"]):
        return False
    if "min_text_nodes" in selector and candidate.text_nodes < int(selector["min_text_nodes"]):
        return False
    if selector.get("exclude_as_body_table") and not candidate.is_title_table:
        return False
    if selector.get("exclude_title_box") and candidate.is_title_table:
        return False
    if "sample_text" in selector and not _contains_or_equals(candidate.sample_text, str(selector["sample_text"])):
        return False
    if "previous_text" in selector and not _contains_or_equals(candidate.previous_text, str(selector["previous_text"])):
        return False
    if "next_text" in selector and not _contains_or_equals(candidate.next_text, str(selector["next_text"])):
        return False
    if "header_contains" in selector:
        expected_headers = [str(value) for value in selector["header_contains"]]
        if not all(expected in candidate.header_texts for expected in expected_headers):
            return False
    if _matches_forbid(candidate, list(selector.get("forbid", []))):
        return False
    return True


def select_candidate(spec: PrototypeSpec, inventory: TemplateInventory) -> TemplateCandidate:
    matches = [
        candidate
        for candidate in inventory.candidates
        if matches_selector(candidate, spec.selector, spec.role)
    ]
    if not matches:
        raise ProfileResolutionError(
            f"prototype {spec.id} has no matching template candidate",
            _candidate_pool(spec, inventory),
        )
    if len(matches) > 1:
        raise ProfileResolutionError(
            f"prototype {spec.id} is ambiguous: {len(matches)} template candidates match",
            matches,
        )
    return matches[0]
