"""The administrator file is `authoring_choices.json` in the recordings folder:
`{"default": id, "items": [{"id", "alias", "on", "excerpts", "url", "model"}]}`. Without it spark and opus are allowed.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import local_llm, reference_consent
from .ai import catalog, engines, send
from .fake_models import fake_scenario
from .fileio import atomic_write_text
from .job import build_authoring_runner_for
from .text_runner import TextRunner

log = logging.getLogger(__name__)

CHOOSE_AGAIN = "작성 방식을 다시 고르세요."
CHOOSE_AI = "회의록을 쓰려면 작성 AI를 고르세요."
DEFAULT_ID = catalog.DEFAULT_ID


@dataclass(frozen=True)
class Choice:
    id: str
    review: Optional[str] = None
    excerpts: bool = True
    default_on: bool = True
    places: Optional[frozenset] = None
    complete: Optional[Callable] = None
    tools: Optional[Any] = None
    legacy_reference_confirmed: bool = False
    admin_allows_sources: bool = True
    still_on: Optional[Callable[[], bool]] = field(default=None, compare=False)
    response_share_brief: bool = False
    team_document: bool = False
    key_source: str = ""
    account_id: Optional[str] = field(default=None, compare=False, repr=False)

    @property
    def may_send_sourced_text(self) -> bool:
        return self.legacy_reference_confirmed or (self.tools is not None and self.tools.search_consent is not None)


@dataclass(frozen=True)
class HostAI:

    id: str
    name: str
    places: frozenset
    complete: Callable
    own: bool = False
    key_source: str = ""


@dataclass(frozen=True)
class Host:
    connected: Callable[..., tuple[str, dict[str, HostAI]]]
    voice: Callable[..., frozenset]
    inputs: Callable[[Any, Callable[[], bool]], dict]
    excerpts_token: Callable[[str], str] = lambda provider: ""
    account_role: Callable[[Optional[str]], str] = lambda account_id: "solo"
    voice_key_source: Callable[[Optional[str]], str] = lambda account_id: ""

    def connected_for(self, account_id: Optional[str]) -> tuple[str, dict[str, HostAI]]:
        return self.connected(account_id) if account_id is not None else self.connected()

    def voice_for(self, account_id: Optional[str]) -> frozenset:
        return self.voice(account_id) if account_id is not None else self.voice()


HOST_IDS = tuple(catalog.ENGINES)
TEAM_DEFAULT_IDS = catalog.TEAM_DEFAULT_IDS
_HOSTS: dict[Path, Host] = {}


def set_host(root: Path, host: Optional[Host]) -> None:
    if host is None:
        _HOSTS.pop(Path(root).resolve(), None)
    else:
        _HOSTS[Path(root).resolve()] = host


def host_for(root: Path) -> Optional[Host]:
    return _HOSTS.get(Path(root).resolve()) if _HOSTS else None


def accepts(value: str) -> bool:
    return value in CATALOG or bool(_HOSTS) and value in HOST_IDS


NAMES = {c.id: c.name for c in catalog.CHOICES.values()}
ALIAS_LIMIT = 40


def _stays_here(engine: str) -> bool:
    return bool(engine) and catalog.ENGINES[engine].place is None


CATALOG = {c.id: Choice(c.id, review=c.review, excerpts=c.excerpts, default_on=c.default_on,
                        places=frozenset() if _stays_here(c.engine) else None, team_document=True)
           for c in catalog.CHOICES.values()}


def _gemini_key() -> str:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""


class SettingsRefused(ValueError):
    safe_to_show = True


def _local_model(item: dict) -> Optional[local_llm.LocalModel]:
    try:
        return local_llm.LocalModel(item.get("url", ""), item.get("model", ""))
    except local_llm.LocalAIError:
        return None


def _connected(choice_id: str, item: dict) -> bool:
    engine = catalog.CHOICES[choice_id].engine
    connect = catalog.ENGINES[engine].connect if engine else "login"
    if connect == "address":
        return _local_model(item) is not None and bool(item.get("model"))
    return connect != "key" or bool(_gemini_key())


def settings_path(root: Path) -> Path:
    return Path(root) / "authoring_choices.json"


def _settings(root: Path) -> tuple[str, dict[str, dict]]:
    try:
        raw = json.loads(settings_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "", {}
    return _parsed(raw, host_for(root) is not None)


_UNREADABLE = (OSError, ValueError, TypeError, KeyError, AttributeError)


def host_settings(root: Path) -> Optional[tuple[str, dict[str, dict]]]:
    try:
        return _settings(root)
    except _UNREADABLE:
        return None


def _parsed(raw: Any, personal: bool) -> tuple[str, dict[str, dict]]:
    default = str(raw.get("default") or "")
    items = {item["id"]: item for item in raw.get("items", [])}
    if len(items) != len(raw.get("items", [])):
        raise ValueError("a choice id is listed twice")
    ais = set(HOST_IDS) if personal else set(CATALOG) - {"none"}
    if set(raw) - {"default", "items"} or set(items) - ais or default not in ais | {""} \
            or any(set(item) - {"id", "alias", "on", "excerpts"} - ({"url", "model"} if i == "local" else set())
                   for i, item in items.items()):
        raise ValueError("unknown setting name or choice id")
    if any(not isinstance(item.get(key, True), bool) for item in items.values() for key in ("on", "excerpts")):
        raise ValueError("on and excerpts must be true or false")
    if any(not isinstance(item.get(key, ""), str) for item in items.values() for key in ("url", "model")):
        raise ValueError("url and model must be text")
    return default, items


def _on(items: dict, choice_id: str) -> bool:
    return items.get(choice_id, {}).get("on", CATALOG[choice_id].default_on)


def _pick(root: Path, stored: str, account_id: Optional[str] = None) -> tuple[Optional[Choice], str]:
    if stored == "none":
        return CATALOG["none"], ""
    try:
        default, items = _settings(root)
    except _UNREADABLE:
        log.warning("authoring_choices.json is unreadable; no AI is allowed", exc_info=True)
        return None, CHOOSE_AGAIN
    host = host_for(root)
    if host is not None:
        return _pick_host(host, stored, default, items, account_id)
    on = [i for i in CATALOG if i != "none" and _on(items, i) and _connected(i, items.get(i, {}))]
    if not stored and not on:
        return CATALOG["none"], ""
    wanted = stored or default or DEFAULT_ID
    if wanted not in on:
        return None, CHOOSE_AGAIN
    choice = CATALOG[wanted]
    if wanted == "local":
        local = items[wanted]
        permit = send.permit("local", lambda: _pick(root, wanted, account_id)[0] is not None)
        write = engines.writer("local", url=local["url"], model=local["model"])
        return replace(choice, complete=send.Bound(permit, write, local["model"]), response_share_brief=True), ""
    if not items.get(wanted, {}).get("excerpts", True):
        return replace(choice, excerpts=False, admin_allows_sources=False), ""
    return choice, ""


def _pick_host(host: Host, stored: str, default: str, items: dict,
               account_id: Optional[str] = None) -> tuple[Optional[Choice], str]:
    chosen, ais = host.connected_for(account_id)
    on = [i for i, ai in ais.items() if ai.own or items.get(i, {}).get("on", True)]
    role = host.account_role(account_id)
    if stored in TEAM_DEFAULT_IDS or role == "guest":
        stored = ""
    if not stored and not on:
        return CATALOG["none"], ""
    wanted = stored or default or chosen
    if not stored and wanted in ais and ais[wanted].own:
        return CATALOG["none"], ""
    if wanted not in on:
        if not stored and role != "solo":
            return CATALOG["none"], ""
        return None, CHOOSE_AGAIN
    ai = ais[wanted]
    allowed = items.get(wanted, {}).get("excerpts", True)
    searches = allowed and reference_consent.supports_reference_consent(ai.id)
    return Choice(ai.id, excerpts=searches, admin_allows_sources=allowed, places=ai.places,
                  complete=ai.complete, key_source=ai.key_source), ""


def resolve(root: Path, stored: str, account_id: Optional[str] = None) -> Optional[Choice]:
    choice = _pick(root, stored, account_id)[0]
    if choice is None:
        return None
    def still_on():
        current = _pick(root, choice.id, account_id)[0]
        return current is not None and current.id == choice.id and current.key_source == choice.key_source

    return replace(choice, account_id=account_id, still_on=still_on)


def refusal(root: Path, stored: str, account_id: Optional[str] = None) -> str:
    return _pick(root, stored, account_id)[1] or CHOOSE_AGAIN


def writer_for(root: Path, stored: str, account_id: Optional[str] = None) -> Optional[Choice]:
    choice = resolve(root, stored, account_id)
    return None if choice is None or choice.id == "none" else choice


def may_send_sources(root: Path, current: Optional[Choice], proof: Optional[reference_consent.ConsentProof],
                     places: Iterable[str], *, session_id: Optional[str] = None) -> bool:
    return (current is not None and current.admin_allows_sources
            and reference_consent.still_granted(root, proof, places, session_id=session_id))


def runner_for(choice: Choice, spark_runner: Any) -> Any:
    if choice.tools is not None and not fake_scenario():
        from .source_writer import runner
        return runner(choice)
    personal_host = choice.places is not None
    sends_sourced_base = personal_host or choice.may_send_sourced_text
    if choice.complete is not None:
        return TextRunner(choice.complete, sends_sourced_base=sends_sourced_base,
                          response_share_brief=choice.response_share_brief, team_document=choice.team_document)
    if choice.id == "opus":
        return build_authoring_runner_for("opus")
    if choice.id == "gemini":
        permit = send.permit(choice.id, choice.still_on or (lambda: False))
        bound = send.Bound(permit, engines.writer(choice.id, key=_gemini_key()))
        return TextRunner(bound, sends_sourced_base=sends_sourced_base, team_document=choice.team_document)
    return spark_runner if choice.id == "spark" else None


def _alias(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isprintable()).strip()[:ALIAS_LIMIT]


def voice_places(root: Path, account_id: Optional[str] = None) -> frozenset:
    from .press import VOICE

    host = host_for(root)
    return frozenset({VOICE}) if host is None else host.voice_for(account_id)


def _default_id(root: Path, account_id: Optional[str] = None) -> str:
    default = resolve(root, "", account_id)
    return default.id if default else ""


def listing(root: Path, account_id: Optional[str] = None) -> dict:
    from .press import writer_places

    try:
        _, items = _settings(root)
    except _UNREADABLE:
        items = {}
    host = host_for(root)
    ais = host.connected_for(account_id)[1] if host else {}
    choices = []
    for choice_id in ais if host else CATALOG:
        choice = resolve(root, choice_id, account_id)
        if choice is None:
            continue
        builtin = ais[choice_id].name if choice_id in ais else NAMES[choice_id]
        sends = writer_places(choice_id) if choice.places is None else choice.places
        alias = "" if choice_id in ais and ais[choice_id].own else _alias(items.get(choice_id, {}).get("alias"))
        if alias and choice.key_source == "shared":
            alias += " (공용 키)"
        item = {"id": choice_id, "name": alias or builtin,
                "sends_to": sorted(sends), "excerpts": choice.excerpts}
        if choice.key_source:
            item["key_source"] = choice.key_source
        if host:
            item["excerpts_for"] = host.excerpts_token(choice_id) if sends else ""
            item["asks_excerpts"] = bool(item["excerpts_for"])
        choices.append(item)
    if host:
        choices.append({"id": "none", "name": NAMES["none"], "sends_to": [], "excerpts": True})
    listed = {"default": _default_id(root, account_id), "voice": sorted(voice_places(root, account_id)), "choices": choices}
    if host:
        listed["same_as_default"] = list(TEAM_DEFAULT_IDS)
        if source := host.voice_key_source(account_id):
            listed["voice_key_source"] = source
    return listed


def admin_view(root: Path, account_id: Optional[str] = None) -> dict:
    try:
        default, items = _settings(root)
        readable = True
    except _UNREADABLE:
        default, items, readable = "", {}, False
    host = host_for(root)
    entries = []
    if host:
        chosen, ais = host.connected_for(account_id)
        for choice_id, ai in ais.items():
            item = items.get(choice_id, {})
            entries.append({"id": choice_id, "builtin": ai.name, "alias": item.get("alias", ""),
                            "on": item.get("on", True), "connected": True})
        return {"personal": True, "readable": readable, "default": default or chosen, "items": entries}
    for choice_id in CATALOG:
        if choice_id == "none":
            continue
        item = items.get(choice_id, {})
        entry = {"id": choice_id, "builtin": NAMES[choice_id], "alias": item.get("alias", ""),
                 "on": _on(items, choice_id), "connected": _connected(choice_id, item)}
        if choice_id == "local":
            entry.update(url=item.get("url", ""), model=item.get("model", ""))
        else:
            entry["excerpts"] = item.get("excerpts", True)
        entries.append(entry)
    return {"personal": False, "readable": readable, "default": default or DEFAULT_ID, "items": entries}


def _check_local(root: Path, item: dict) -> None:
    url, model = item.get("url", ""), item.get("model", "")
    if not (url or model or item.get("on")):
        return
    if not (url and model):
        raise SettingsRefused("로컬 AI 주소와 모델 이름을 적어 주세요.")
    try:
        checked = local_llm.LocalModel(url, model)
        try:
            before = _settings(root)[1].get("local", {})
        except _UNREADABLE:
            before = {}
        if (before.get("url"), before.get("model")) != (url, model):
            checked.check()
    except local_llm.LocalAIError as exc:
        raise SettingsRefused(exc.message_keeping("이전 설정")) from exc


def _write_settings(root: Path, default: str, items: dict[str, dict]) -> None:
    stored = {"default": default,
              "items": [{**item, "alias": _alias(item["alias"])} if "alias" in item else item
                        for item in items.values()]}
    atomic_write_text(settings_path(root), json.dumps(stored, ensure_ascii=False, indent=1))


def guest_listing(root: Path, account_id: Optional[str] = None) -> dict:
    full = listing(root, account_id)
    writer = resolve(root, DEFAULT_ID, account_id)
    result = {"default": writer.id if writer else "", "voice": full["voice"],
               "same_as_default": list(dict.fromkeys((*CATALOG, *HOST_IDS))) if host_for(root) else list(CATALOG),
               "choices": [{key: item[key] for key in ("id", "name", "sends_to", "key_source") if key in item}
                           for item in full["choices"] if writer and item["id"] == writer.id]}
    if "voice_key_source" in full:
        result["voice_key_source"] = full["voice_key_source"]
    return result


def save(root: Path, raw: Any) -> None:
    try:
        default, items = _parsed(raw, host_for(root) is not None)
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("unreadable settings") from exc
    if "local" in items and host_for(root) is None:
        items["local"] = {k: v.strip() if isinstance(v, str) else v for k, v in items["local"].items()}
        _check_local(root, items["local"])
    _write_settings(root, default, items)


def clear_default(root: Path) -> None:
    try:
        default, items = _parsed(json.loads(settings_path(root).read_text(encoding="utf-8")), True)
    except _UNREADABLE:
        return
    if default:
        _write_settings(root, "", items)
