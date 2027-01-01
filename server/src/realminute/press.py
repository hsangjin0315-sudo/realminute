from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from . import authoring_choices
from .ai import catalog

NEEDS_PRESS = "「전사·회의록 만들기」를 눌러 주세요. 누르기 전에는 외부로 보내지 않습니다."
CHANGED_PLACES = "보내는 곳이 바뀌었습니다. 다시 눌러 주세요."
VOICE = catalog.ENGINES["gemini"].place.id
CAPTIONS = "google"
TRANSLATION = "caption-translation"


def shown_places(shown: Any) -> Optional[list[str]]:
    listed = shown.get("sends_to") if isinstance(shown, dict) else None
    return listed if isinstance(listed, list) and all(isinstance(place, str) for place in listed) else None


def writer_places(choice_id: str) -> set[str]:
    return catalog.places(catalog.uses(choice_id))


def review_places(choice_id: str) -> set[str]:
    return catalog.places(catalog.uses(choice_id)[-1:])


def refusal(root: Path, stored: str, shown: Any, *, write: bool, transcribe: bool,
            required: bool, choice: Optional[authoring_choices.Choice] = None,
            press_only_to_send: bool = False, account_id: Optional[str] = None) -> Optional[str]:
    if shown is None:
        if required and press_only_to_send:
            writer = (choice or authoring_choices.writer_for(root, stored, account_id)) if write else None
            sends = frozenset() if writer is None else (
                writer_places(writer.id) if writer.places is None else writer.places)
            required = bool(sends) or (transcribe and bool(authoring_choices.voice_places(root, account_id)))
        return NEEDS_PRESS if required else None
    choice = (choice or authoring_choices.writer_for(root, stored, account_id)) if write else None
    if write and choice is None:
        return authoring_choices.refusal(root, stored, account_id)
    listed = shown_places(shown)
    if listed is None:
        return CHANGED_PLACES
    if write and (shown.get("choice") != choice.id
                  or (choice.key_source or "key_source" in shown)
                  and shown.get("key_source", "own") != choice.key_source):
        return CHANGED_PLACES
    writing = set()
    if write:
        writing = set(writer_places(choice.id) if choice.places is None else choice.places)
    voice = authoring_choices.voice_places(root, account_id)
    needed = writing | (voice if transcribe else set())
    return None if needed <= set(listed) <= writing | voice else CHANGED_PLACES
