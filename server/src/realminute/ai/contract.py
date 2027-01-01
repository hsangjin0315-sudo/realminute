from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple, Optional


@dataclass(frozen=True)
class Place:
    """`id` is what stored consents name; renaming it withdraws them."""

    id: str
    vendor: str
    terms: str
    hosts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Engine:
    id: str
    name: str
    place: Optional[Place]
    connect: Literal["login", "key", "address"]
    provider: str


class Use(NamedTuple):
    engine: str
    model: str


@dataclass(frozen=True)
class Choice:
    id: str
    name: str
    engine: str = ""
    review: Optional[str] = None
    company_tools: bool = False
    excerpts: bool = True
    default_on: bool = True
