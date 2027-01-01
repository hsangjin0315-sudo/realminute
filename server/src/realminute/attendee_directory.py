from __future__ import annotations

import json
import os
import stat
import unicodedata
from typing import NotRequired, TypedDict


class Person(TypedDict):
    department: str
    name: str
    role: NotRequired[str]


class Directory(TypedDict):
    organization: str
    people: list[Person]


MAX_BYTES = 256 * 1024
MAX_PEOPLE = 1000
MAX_FIELD_LENGTH = 100


def _field(value: object) -> str:
    if not isinstance(value, str) or any(
        char in ":：,、，" or unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}
        for char in value
    ):
        raise ValueError
    result = unicodedata.normalize("NFC", value.strip())
    if not 0 < len(result) <= MAX_FIELD_LENGTH:
        raise ValueError
    return result


def read_directory() -> Directory | None:
    path = os.environ.get("MINUTES_ATTENDEE_DIRECTORY")
    if not path:
        return None
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.keys() != {"organization", "people"}:
        raise ValueError
    organization = _field(data["organization"])
    rows = data["people"]
    if not isinstance(rows, list) or len(rows) > MAX_PEOPLE:
        raise ValueError
    people: list[Person] = []
    labels: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not {"department", "name"} <= row.keys() <= {"department", "name", "role"}:
            raise ValueError
        person: Person = {"department": _field(row["department"]), "name": _field(row["name"])}
        if "role" in row:
            person["role"] = _field(row["role"])
        label = " ".join(filter(None, (person["name"], person.get("role"))))
        if label in labels:
            raise ValueError
        labels.add(label)
        people.append(person)
    return {"organization": organization, "people": people}
