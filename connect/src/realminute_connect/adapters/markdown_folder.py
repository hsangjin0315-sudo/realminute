"""Adapter for a folder of Markdown files — an LLM-maintained wiki, an Obsidian vault, notes.

Layout it understands (all parts optional):

    <root>/
      projects/<project>/Home.md     one folder per project; Home.md (or index.md) is its main page
      projects/<project>/*.md        project documents
      meetings/*.md                  minutes and weekly plans; published minutes go here too
      knowledge/*.md                 one page per term; page titles become vocabulary entries
      **/*.md                        everything else is searchable knowledge

YAML front matter is read when present (title, date or updated, tags, type, status, project).
A document counts as minutes when its type is "minutes" or — inside the
meetings folder only — its title or file name says so ("minutes", "회의록"),
unless it is a guide or template about minutes ("template", "guide", "양식",
"가이드" ...); as a weekly plan when a tag, title or file name says "weekly plan" /
"주간계획". A document belongs to a project when it sits in the project's folder, names it in
front matter, or links into the project's folder.

Document ids are paths relative to the root. They are opaque to clients.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import urllib.parse
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..adapter import InvalidInput, NotFound
from ..convert import RECORD_NAME, _within
from ..selected_folder import HANGUL, SelectedFolder, SourceUnreachable
from ..semantic import SemanticIndex, Unavailable
from ..spec import (
    MAX_DOCUMENT_CHARS,
    MAX_SEARCH_LIMIT,
    MAX_SNIPPET_CHARS,
    ContextResult,
    Document,
    LearnResult,
    Project,
    ProjectList,
    PublishResult,
    SearchResult,
    VocabularyEntry,
    VocabularyResult,
)
from ..textsearch import Bm25Index, index_tokens, tokenize

_FRONT_OPEN = re.compile(r" {0,3}---[ \t]*\r?\n")
_FRONT_CLOSE = re.compile(r"\r?\n---[ \t]*\r?\n?")
_H1 = re.compile(r"^ {0,3}#{1,6}[ \t]+(\S.*?)(?:[ \t]+#+)?[ \t]*$", re.M)
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_THEMATIC = re.compile(r"^ {0,3}((\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$")
_MD_LINK_OPEN = re.compile(r"\[([^\]]*)\]\(")
_MD_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_IMAGE_OPEN = re.compile(r"!\[([^\]]*)\]\(")
_MD_CODE_SPAN = re.compile(r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>[\s\S]*?)(?<!`)(?P=ticks)(?!`)")
_MD_CODE_OR_COMMENT = re.compile(_MD_CODE_SPAN.pattern + r"|(?P<comment><!--[\s\S]*?-->)")
_MD_ESCAPE = re.compile(r"\\([\\`*_\[\]{}()#+\-.!|<>])")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_LINK = re.compile(r'\]\(\s*(?:<([^<>]*)>|([^)\s]+))(?:\s+(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\((?:\\.|[^)\\])*\)))?\s*\)')
_LINK_DEF = re.compile(r"^[ \t]{0,3}\[[^\]]+\]:\s*<?([^>\s]+)>?", re.M)
_AUTOLINK = re.compile(r"<([^<>\s]+)>")
_WIKILINK = re.compile(r"!?\[\[([^\[\]]+)\]\]")
_DATE_IN_NAME = re.compile(r"(?<![0-9])(\d{4}-\d{1,2}-\d{1,2}|\d{8}|\d{6})(?![0-9])")
_MINUTES = re.compile(r"minutes|회의록", re.I)
_GUIDE_TEMPLATE = re.compile(
    r"template|guide|양식|가이드|작성\s?법|사용\s?법|매뉴얼|manual|how[\s_-]?to", re.I
)
_WEEKLY = re.compile(r"weekly[\s_-]?plan|주간\s?계획", re.I)

# Single vocabulary store (#310): the connector and the minutes engine share one
# glossary.jsonl. The stored kind names are the engine's Korean set; the connector
# accepts both English (spec.py) and Korean (context.py) kinds on input and always
# reports English kinds, so the exchange spec is unchanged.
_KIND_EN_TO_KO = {
    "person": "인물",
    "organization": "기관",
    "place": "국가·지역",
    "project": "사업",
    "term": "용어",
}
_KIND_KO_TO_EN = {ko: en for en, ko in _KIND_EN_TO_KO.items()}
_VOCAB_KINDS_EN = frozenset(_KIND_EN_TO_KO)
_GLOSSARY_FILE = "glossary.jsonl"
_GLOSSARY_LOCK = "glossary.lock"
_LEGACY_VOCAB_FILE = "vocabulary.jsonl"
_MIGRATION_MARKER = "vocabulary.migrated.json"
_GLOSSARY_SOURCES = ("seed", "learned", "user", "manual")
# Engine source ranks (server/src/realminute/context.py SOURCE_RANK): higher
# sources overwrite lower ones when two records share an identity.
_SOURCE_RANK = {"seed": 1, "learned": 2, "manual": 3, "user": 4}

try:
    import fcntl
except ImportError:  # flock이 없는 환경(Windows)
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:  # POSIX 등 msvcrt가 없는 환경
    msvcrt = None  # type: ignore[assignment]


def _kind_to_storage(kind: str) -> str | None:
    """Learn 입력 kind → 저장용 한글 kind. 알 수 없으면 None."""
    text = (kind or "").strip()
    if text in _KIND_KO_TO_EN:
        return text
    return _KIND_EN_TO_KO.get(text)


def _kind_to_report(kind: str) -> str | None:
    """저장된 kind → vocabulary() 출력용 영문 kind. 알 수 없으면 None."""
    text = (kind or "").strip()
    if text in _VOCAB_KINDS_EN:
        return text
    return _KIND_KO_TO_EN.get(text)


def _glossary_record_id(canonical: object, kind: object) -> str:
    """Engine identity for a stored record: same formula as entry_id in
    server/src/realminute/context.py (`kind|lowercased canonical`, sha1)."""
    base = f"{kind}|{str(canonical or '').strip().lower()}"
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]


def _clean_variants(values: object, canonical: str) -> list:
    canon = (canonical or "").strip().lower()
    out: list = []
    seen: set[str] = set()
    for raw in values if isinstance(values, list) else []:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower()
        if key == canon or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _union_variants(base: object, extra: object, canonical: str) -> list:
    canon = (canonical or "").strip().lower()
    out = _clean_variants(base, canonical)
    seen = {v.lower() for v in out}
    for raw in extra if isinstance(extra, list) else []:
        text = str(raw or "").strip()
        if not text or text.lower() == canon or text.lower() in seen:
            continue
        seen.add(text.lower())
        out.append(text)
    return out


def _find_merge_slot(slots: list[dict], inc: dict) -> dict | None:
    """Stored record for an incoming one: same id first, then the engine's
    rename rule (same kind, incoming canonical in existing aliases or back)."""
    want = _glossary_record_id(inc.get("canonical"), inc.get("kind"))
    for slot in slots:
        if _glossary_record_id(slot.get("canonical"), slot.get("kind")) == want:
            return slot
    inc_canon = str(inc.get("canonical") or "").strip().lower()
    inc_aliases = {str(a or "").strip().lower()
                   for a in (inc.get("aliases") or []) if isinstance(inc.get("aliases"), list)} - {""}
    for slot in slots:
        if slot.get("kind") != inc.get("kind"):
            continue
        slot_aliases = {str(a or "").strip().lower()
                        for a in (slot.get("aliases") or []) if isinstance(slot.get("aliases"), list)} - {""}
        slot_canon = str(slot.get("canonical") or "").strip().lower()
        if (inc_canon and inc_canon in slot_aliases) or (slot_canon and slot_canon in inc_aliases):
            return slot
    return None


def _union_into(slot: dict, inc: dict, canonical: str) -> None:
    """Union projects/variants/evidence/weight into a stored record (in place).
    Mirrors the engine's kept-branch: these accumulate regardless of rank."""
    pool: list[str] = []
    for key in ("projects", "project_ids"):
        for source in (slot.get(key), inc.get(key)):
            if isinstance(source, list):
                pool.extend(str(p) for p in source)
    seen: set[str] = set()
    union = [p for p in pool if p and not (p in seen or seen.add(p))]
    if union:
        # The engine reads "projects"; the connector reads either.
        slot["projects"] = union
        slot["project_ids"] = union
    slot["aliases"] = _union_variants(slot.get("aliases"), inc.get("aliases"), canonical)
    slot["misheard"] = _union_variants(slot.get("misheard"), inc.get("misheard"), canonical)
    new_ev = inc.get("evidence")
    if isinstance(new_ev, dict) and new_ev:
        old_ev = slot.get("evidence")
        base = old_ev if isinstance(old_ev, dict) else {}
        merged = {**base, **new_ev}
        if merged != base:
            slot["evidence"] = merged
    try:
        weight = max(float(slot.get("weight") or 0.0), float(inc.get("weight") or 0.0))
    except (TypeError, ValueError):
        weight = 0.0
    if weight and weight != (slot.get("weight") or 0):
        slot["weight"] = weight


def _stage_migrated_variants(slot: dict, inc: dict) -> None:
    """Keep unverified variants in the engine's pending_variants format.

    Migration has no user-edit sessions and cannot confirm a variant. Leave
    active fields and existing evidence intact so later engine user edits can
    confirm these candidates through the usual two-session policy.
    """
    old_evidence = slot.get("evidence")
    evidence = dict(old_evidence) if isinstance(old_evidence, dict) else {}
    old_pending = evidence.get("pending_variants")
    pending = dict(old_pending) if isinstance(old_pending, dict) else {}
    canonical = str(slot.get("canonical") or "").strip().lower()
    present = {canonical}
    for field_name in ("aliases", "misheard"):
        values = slot.get(field_name)
        if isinstance(values, list):
            present.update(str(value or "").strip().lower() for value in values)
    for field_name in ("aliases", "misheard"):
        values = inc.get(field_name)
        for raw in values if isinstance(values, list) else []:
            text = str(raw or "").strip()
            if not text or text.lower() in present:
                continue
            if not isinstance(pending.get(text), dict):
                pending[text] = {"sessions": [], "user_edit_sessions": [], "origin": ""}
    if pending:
        evidence["pending_variants"] = pending
        slot["evidence"] = evidence


def _merge_record(slot: dict, inc: dict) -> None:
    """Merge one incoming record into a stored one (in place), using the
    engine's source-rank/status rules: a higher source rewrites fields (a
    renamed canonical survives as an alias), tentative arrivals never rewrite
    a confirmed entry, confirmed promotes tentative/retired, retired retires.

    Tentative migration collisions stage variants in evidence.pending_variants
    without changing any active confirmed fields, as the engine does."""
    old_status = slot.get("status") or "confirmed"
    new_status = inc.get("status") or "confirmed"
    old_rank = _SOURCE_RANK.get(slot.get("source"), 0)
    new_rank = _SOURCE_RANK.get(inc.get("source"), 0)
    if new_status == "tentative" and old_status == "confirmed":
        _stage_migrated_variants(slot, inc)
        return
    if new_rank >= old_rank:
        if new_status != "tentative":
            prev = str(slot.get("canonical") or "")
            new_canon = str(inc.get("canonical") or "")
            if new_canon.strip().lower() != prev.strip().lower():
                slot["aliases"] = _union_variants(slot.get("aliases"), [prev], new_canon)
                slot["canonical"] = new_canon
            if inc.get("kind") is not None and inc.get("kind") != slot.get("kind"):
                slot["kind"] = inc.get("kind")
            if inc.get("source") != slot.get("source"):
                slot["source"] = inc.get("source")
        _union_into(slot, inc, str(slot.get("canonical") or ""))
    else:
        _union_into(slot, inc, str(slot.get("canonical") or ""))
    if new_status == "confirmed" and old_status in ("tentative", "retired"):
        slot["status"] = "confirmed"
    elif new_status == "retired" and old_status != "retired" and new_rank >= old_rank:
        slot["status"] = "retired"


@dataclass
class _Doc:
    id: str
    path: Path
    title: str
    body: str
    meta: dict
    date: str
    kind: str
    projects: set[str] = field(default_factory=set)


def _parse_date(value) -> str:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str):
        v = value.strip()
        if re.fullmatch(r"\d{8}", v):
            v = f"{v[:4]}-{v[4:6]}-{v[6:8]}"
        if re.fullmatch(r"\d{6}", v):
            v = f"20{v[:2]}-{v[2:4]}-{v[4:6]}"
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", v)
        if m:
            try:  # a date that cannot exist (month 13, February 30) is no date at all
                return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
            except ValueError:
                return ""
    return ""


def _front_offset(text: str) -> int:
    pos = 0
    if text.startswith("\ufeff"):
        pos = 1
    while True:
        m = re.match(r"[ \t]*\r?\n", text[pos:])
        if m:
            pos += m.end()
            continue
        m = re.match(r"<!--[\s\S]*?-->[ \t]*\r?\n?", text[pos:])
        if m:
            pos += m.end()
            continue
        break
    return pos


def _split_front(text: str) -> tuple[dict, str]:
    pos = _front_offset(text)
    start = _FRONT_OPEN.match(text, pos)
    if not start:
        return {}, text
    close = _FRONT_CLOSE.search(text, start.end())
    if not close:
        return {}, text
    try:
        meta = yaml.safe_load(text[start.end():close.start()])
    except yaml.YAMLError:
        return {}, text
    if meta is None:
        return {}, text[close.end():]
    if not isinstance(meta, dict):
        return {}, text
    return meta, text[close.end():]


def _sub_balanced(open_re: re.Pattern, text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in open_re.finditer(text):
        if m.start() < pos:
            continue
        depth = 1
        i = m.end()
        while i < len(text):
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if depth != 0:
            continue
        out.append(text[pos:m.start()])
        out.append(m.group(1))
        pos = i + 1
    out.append(text[pos:])
    return "".join(out)


def _strip_inline_markup(text: str) -> str:
    spans: list[str] = []

    def _stash(m: re.Match) -> str:
        spans.append(m.group("code"))
        return f"\x00{len(spans) - 1}\x00"

    out = _MD_CODE_SPAN.sub(_stash, text)
    out = _sub_balanced(_MD_IMAGE_OPEN, out)
    out = _sub_balanced(_MD_LINK_OPEN, out)
    out = _MD_REF_LINK.sub(r"\1", out)
    out = _WIKILINK.sub(lambda m: m.group(1).split("|", 1)[-1].lstrip("!"), out)

    def _autolink(m: re.Match) -> str:
        inner = m.group(1)
        if "://" in inner or "@" in inner or re.search(r"\.[a-zA-Z]{2,}$", inner):
            return inner
        return m.group(0)

    out = _AUTOLINK.sub(_autolink, out)
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
    out = re.sub(r"__(.+?)__", r"\1", out)
    out = re.sub(r"~~(.+?)~~", r"\1", out)
    out = re.sub(r"\*(.+?)\*", r"\1", out)
    out = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", out)
    out = _MD_ESCAPE.sub(r"\1", out)
    for i, content in enumerate(spans):
        out = out.replace(f"\x00{i}\x00", content)
    return " ".join(out.split())


def _clean_heading_text(raw: object) -> str:
    text = str(raw or "").strip()
    if not text or re.fullmatch(r"#+", text):
        return ""
    text = _strip_inline_markup(text)
    text = text.strip()
    if not text or re.fullmatch(r"[#*_`~\s]+", text):
        return ""
    return text


def _blank_comment_spans(text: str) -> str:
    return _MD_CODE_OR_COMMENT.sub(
        lambda m: "\n" * m.group(0).count("\n") if m.group("comment") is not None else m.group(0),
        text,
    )


def _has_comment_marker(text: str) -> bool:
    text = _MD_CODE_SPAN.sub("", text)
    return "<!--" in text or "-->" in text


def _extract_title(body: str, fallback: str) -> str:
    lines = _blank_comment_spans(_without_fenced_code(body)).splitlines()
    for i, line in enumerate(lines):
        if _has_comment_marker(line):
            continue
        m = _H1.match(line)
        if m:
            cleaned = _clean_heading_text(m.group(1))
            if cleaned:
                return cleaned
            continue
        if _SETEXT.match(line):
            buf: list[str] = []
            for j in range(i - 1, -1, -1):
                prev = lines[j]
                if not prev.strip():
                    break
                if _H1.match(prev) or _SETEXT.match(prev) or _THEMATIC.match(prev):
                    break
                if re.match(r" {0,3}(>\s?|[-*+]\s+|\d+[.)]\s+|\|)", prev):
                    buf = []
                    break
                buf.append(prev.strip())
            if buf:
                raw = " ".join(reversed(buf))
                if _has_comment_marker(raw):
                    continue
                cleaned = _clean_heading_text(raw)
                if cleaned:
                    return cleaned
    return fallback


def _without_fenced_code(body: str) -> str:
    """Body with fenced code blocks removed, so `#` comments inside code are
    never mistaken for headings. Handles ``` and ~~~ fences, including an
    unclosed fence that runs to end of file."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in body.splitlines():
        m = _FENCE.match(line)
        if m:
            seq = m.group(1)
            rest = line[m.end():].strip()
            if not fence_char:
                # ponytail: a backtick fence's info string cannot contain a
                # backtick, so e.g. ```inline example``` is inline code, not an opener
                if seq[0] == "`" and "`" in rest:
                    out.append(line)
                else:
                    fence_char, fence_len = seq[0], len(seq)
                    out.append("")
                continue
            if seq[0] == fence_char and len(seq) >= fence_len and not rest:
                fence_char, fence_len = "", 0
            out.append("")
            continue
        if fence_char:
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def _decode_utf16_without_bom(raw: bytes) -> str | None:
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None
    even_nul = raw[::2].count(b"\x00")
    odd_nul = raw[1::2].count(b"\x00")
    if even_nul == 0 and odd_nul == 0:
        return None
    first = "utf-16-le" if odd_nul >= even_nul else "utf-16-be"
    second = "utf-16-be" if first == "utf-16-le" else "utf-16-le"
    scored: list[tuple[float, str]] = []
    for enc in (first, second):
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, ValueError):
            continue
        score = _utf16_text_score(text)
        if score is not None:
            scored.append((score, text))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) == 2 and scored[0][0] == scored[1][0] and scored[0][1] != scored[1][1]:
        return None
    return scored[0][1]


def _utf16_text_score(text: str) -> float | None:
    if not text or "\x00" in text or "\n" not in text:
        return None
    for ch in text:
        if ch in ("\t", "\n", "\r"):
            continue
        if ord(ch) < 0x20:
            return None
    common = 0
    for ch in text:
        o = ord(ch)
        if (
            ch in ("\t", "\n", "\r")
            or 0x20 <= o <= 0x7E
            or 0xAC00 <= o <= 0xD7A3
            or 0x1100 <= o <= 0x11FF
            or 0x3130 <= o <= 0x318F
            or 0x2018 <= o <= 0x201F
            or 0x3000 <= o <= 0x303F
            or 0xFF00 <= o <= 0xFFEF
        ):
            common += 1
    ratio = common / len(text)
    if ratio < 0.7:
        return None
    return ratio


def _read_markdown(path: Path) -> str | None:
    """Decode a markdown file, or None when it is not readable text."""
    return _decode_markdown(path.read_bytes())


def _decode_markdown(raw: bytes) -> str | None:
    if raw.startswith(_UTF32_BOMS):
        try:
            return raw.decode("utf-32")
        except UnicodeDecodeError:
            return None
    if raw.startswith(_UTF16_BOMS):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return None
    try:
        text: str | None = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is not None and b"\x00" not in raw:
        return text
    if b"\x00" in raw:
        decoded = _decode_utf16_without_bom(raw)
        if decoded is not None:
            return decoded
        return None
    try:
        return raw.decode("cp949")
    except UnicodeDecodeError:
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically so a crash cannot leave a torn prefix behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Binary sibling of _atomic_write_text for glossary rewrites that must
    preserve undecodable lines verbatim (they cannot round-trip through str)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _minutes_file_text(title: str, content: str, date: str, project_id: str | None,
                        metadata: dict | None) -> str:
    front: dict = {"type": "minutes", "title": title, "date": date}
    if project_id:
        front["project"] = project_id
    for k, v in (metadata or {}).items():
        front.setdefault(str(k), v)
    return ("---\n" + yaml.safe_dump(front, allow_unicode=True, sort_keys=False)
            + "---\n\n" + content.rstrip() + "\n")


def _walk_markdown(root: Path):
    # Path.rglob suppresses scan errors such as PermissionError.
    def fail(error: OSError) -> None:
        raise error

    for folder, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        for name in sorted(files):
            path = Path(folder) / name
            if name.startswith(".") or path.suffix.lower() != ".md":
                continue
            try:
                mode = path.stat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(mode):
                yield path


def _front_session(path: Path) -> str | None:
    text = _read_markdown(path)
    value = None if text is None else _split_front(text)[0].get("session_id")
    return None if value is None else str(value)


def _coerce_limit(limit: object) -> int:
    """Validate a limit argument, returning it as an int.

    Raises InvalidInput for non-integer values (e.g. "abc", None, 2.5) and
    for negative values, so MCP clients get a clean tool error instead of
    a raw ValueError/TypeError or a silent empty success.
    """
    if isinstance(limit, bool):
        raise InvalidInput(f"limit must be an integer: {limit!r}")
    if isinstance(limit, int):
        value = limit
    elif isinstance(limit, str):
        try:
            value = int(limit.strip(), 10)
        except (TypeError, ValueError, OverflowError):
            raise InvalidInput(f"limit must be an integer: {limit!r}") from None
    else:
        raise InvalidInput(f"limit must be an integer: {limit!r}") from None
    if value < 0:
        raise InvalidInput(f"limit must be an integer: {limit!r}")
    return value


_VALID_DOC_KINDS = frozenset({"minutes", "weekly-plan", "document"})


def _resolve_glossary_dir(glossary_dir: str | Path | None) -> Path:
    """Single-store directory both sides share: the engine's current location.

    Explicit `glossary_dir` (or `--glossary-dir`) wins, followed by
    `MINUTES_GLOSSARY_DIR` and the engine's resolver (including its host
    default). A standalone connector uses the same XDG/home defaults without
    requiring the engine package to be installed. The knowledge-base root only
    locates the legacy backup, never the shared store.
    """
    if glossary_dir is not None and str(glossary_dir).strip():
        return Path(str(glossary_dir).strip())
    configured = os.environ.get("MINUTES_GLOSSARY_DIR", "").strip()
    if configured:
        return Path(configured)
    try:
        from realminute.context import resolve_glossary_dir
    except ModuleNotFoundError as exc:
        if exc.name not in {"realminute", "realminute.context"}:
            raise
    else:
        return resolve_glossary_dir()
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(data_home) if data_home else Path.home() / ".local" / "share") / "realminute" / "glossary"


def _index_text(doc: _Doc) -> str:
    description = str(doc.meta.get("description") or "").strip()
    return f"{doc.body}\n{description}" if description else doc.body


class MarkdownFolderAdapter:
    def __init__(self, root: str | Path, *, read_only: bool = False,
                  projects_dir: str = "projects", minutes_dir: str = "meetings",
                  knowledge_dir: str = "knowledge",
                  glossary_dir: str | Path | None = None,
                  semantic: SemanticIndex | None = None,
                  selection: SelectedFolder | None = None) -> None:
        self.selection = selection
        self.root = selection.root if selection else Path(root).resolve()
        if selection is None and not self.root.is_dir():
            raise FileNotFoundError(self.root)
        self.projects_dir = projects_dir
        self.minutes_dir = minutes_dir
        self.knowledge_dir = knowledge_dir
        self.read_only = read_only or selection is not None
        self.semantic = semantic
        if semantic is not None:
            originals = [self.root]
            if selection is None:
                try:
                    originals.append(Path(json.loads((self.root / RECORD_NAME).read_text("utf-8"))["source"]))
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if any(_within(semantic.directory.resolve(), folder) for folder in originals):
                raise ValueError("the search index must be outside the source folder")
        # ponytail: coarse lock for _docs/_index; finer locks if reads ever block writes
        self._lock = threading.RLock()
        # Single store (#310): vocabulary lives in glossary.jsonl, shared with the
        # minutes engine. The directory is the engine's current location:
        # explicit glossary_dir, then MINUTES_GLOSSARY_DIR and the engine's
        # host/XDG/home resolution.
        self._glossary_dir = _resolve_glossary_dir(glossary_dir)
        self._vocab_file = self._glossary_dir / _GLOSSARY_FILE
        self._legacy_vocab_file = self.root / ".realminute" / _LEGACY_VOCAB_FILE
        self._migration_marker = self.root / ".realminute" / _MIGRATION_MARKER
        self._docs: dict[str, _Doc] = {}
        self._mtimes: dict[str, tuple[int, int]] = {}
        self._index = Bm25Index()
        self._project_names: dict[str, str] = {}
        if selection is None:
            self._load()
        if self.read_only:
            # Hide the write tools from server.build_server.
            self.vocabulary_learn = None  # type: ignore[assignment]
            self.publish_minutes = None  # type: ignore[assignment]

    # ---------------------------------------------------------------- loading
    @property
    def document_count(self) -> int:
        with self._lock:
            return len(self._docs)

    def _within_root(self, path: Path) -> bool:
        """읽기 전 루트 경계 검사. symlink 탈출 등 루트 밖 해석은 읽지 않는다."""
        try:
            path.resolve().relative_to(self.root)
        except (ValueError, OSError):
            return False
        return True

    def _load(self) -> None:
        with self._lock:
            self._load_locked()

    def _load_locked(self) -> None:
        pdir = self.root / self.projects_dir
        if self._within_root(pdir) and pdir.is_dir():
            for p in sorted(pdir.iterdir()):
                if p.name.startswith("."):
                    continue
                if not self._within_root(p):
                    continue
                if p.is_dir():
                    self._project_names[p.name] = p.name
        for path in sorted(self.root.rglob("*")):
            try:
                if not path.is_file():
                    continue
                if path.suffix.lower() != ".md":
                    continue
                rel = path.relative_to(self.root)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                if not self._within_root(path):
                    continue
                self._track_add_locked(path)
            except OSError as exc:
                # ponytail: one unreadable file must not abort the whole index build
                warnings.warn(f"skipping unreadable file {path}: {exc}", stacklevel=2)
                continue
        for pid in self._project_names:
            home = self._home_doc(pid)
            if home and home.title:
                self._project_names[pid] = home.title
        for doc in self._docs.values():
            doc.projects = self._projects_of(doc.id, doc.meta, doc.body)

    def _stat_sig(self, path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        try:
            if not path.is_file():
                return None
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _remove_locked(self, rel: str) -> None:
        self._docs.pop(rel, None)
        self._mtimes.pop(rel, None)
        self._index.remove(rel)

    def _track_add_locked(self, path: Path) -> _Doc | None:
        try:
            rel = path.relative_to(self.root).as_posix()
        except ValueError:
            return None
        for _ in range(3):
            sig_before = self._stat_sig(path)
            if sig_before is None:
                self._remove_locked(rel)
                return None
            try:
                doc = self._add(path)
            except OSError as exc:
                # one unreadable file must not abort indexing or a read (#608)
                warnings.warn(f"skipping unreadable file {path}: {exc}", stacklevel=2)
                self._remove_locked(rel)
                return None
            if doc is None:
                self._remove_locked(rel)
                return None
            sig_after = self._stat_sig(path)
            if sig_after is None:
                self._remove_locked(rel)
                return None
            if sig_before == sig_after:
                self._mtimes[rel] = sig_after
                return doc
            # The file changed between the read and the recorded signature:
            # the cached document holds bytes from a different version than
            # sig_after. Evict it so the stale bytes can never stick to the
            # new signature, then re-read the current version.
            self._remove_locked(rel)
        self._remove_locked(rel)
        return None

    def _sync_one_locked(self, rel: str) -> _Doc | None:
        """Re-read one indexed id when its file changed, evict it when gone."""
        if rel not in self._docs and rel not in self._mtimes:
            return None
        path = self.root / rel
        if self.selection is not None:
            previous = self._docs.get(rel)
            current = self._read_selected_locked(path)
            return current if current == previous else None
        if not self._within_root(path):
            self._remove_locked(rel)
            return None
        sig = self._stat_sig(path)
        if sig is None:
            self._remove_locked(rel)
            return None
        if rel in self._docs and self._mtimes.get(rel) == sig:
            return self._docs[rel]
        return self._track_add_locked(path)

    def _live_project_ids_locked(self) -> set[str]:
        pdir = self.root / self.projects_dir
        live: set[str] = set()
        try:
            if not self._within_root(pdir) or not pdir.is_dir():
                return live
            for p in sorted(pdir.iterdir()):
                try:
                    if p.name.startswith("."):
                        continue
                    if not self._within_root(p):
                        continue
                    if p.is_dir():
                        live.add(p.name)
                except OSError:
                    continue
        except OSError:
            return set(self._project_names)
        return live

    def _refresh_locked(self) -> None:
        """Rescan the folder so reads see edits, new files and deletions."""
        if self.selection is not None:
            self._docs.clear()
            self._index = Bm25Index()
            for path in self.selection.markdown_paths():
                self._read_selected_locked(path)
            return
        try:
            paths = sorted(self.root.rglob("*"))
        except OSError:
            return
        current: dict[str, Path] = {}
        for path in paths:
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            if path.suffix.lower() != ".md":
                continue
            try:
                rel = path.relative_to(self.root).as_posix()
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel.split("/")):
                continue
            if not self._within_root(path):
                continue
            current[rel] = path
        before_names = dict(self._project_names)
        live = self._live_project_ids_locked()
        for pid in live:
            if pid not in self._project_names:
                self._project_names[pid] = pid
        for rel, path in current.items():
            sig = self._stat_sig(path)
            if sig is None:
                if rel in self._docs:
                    self._remove_locked(rel)
                continue
            if rel not in self._docs or self._mtimes.get(rel) != sig:
                self._track_add_locked(path)
        for rel in list(self._docs):
            if rel not in current:
                self._remove_locked(rel)
        for pid in list(self._project_names):
            if pid not in live:
                del self._project_names[pid]
        for pid in list(self._project_names):
            home = self._home_doc(pid)
            if home and home.title:
                self._project_names[pid] = home.title
            else:
                self._project_names[pid] = pid
        if self._project_names != before_names:
            for doc in self._docs.values():
                doc.projects = self._projects_of(doc.id, doc.meta, doc.body)

    def _ensure_fresh(self) -> None:
        with self._lock:
            self._refresh_locked()

    def _read_selected_locked(self, path: Path) -> _Doc | None:
        try:
            text = _decode_markdown(self.selection.read_markdown(path))
        except SourceUnreachable:
            raise
        except OSError:
            return None
        return self._add_text(path, text) if text is not None else None

    def _add(self, path: Path) -> _Doc | None:
        text = _read_markdown(path)
        return self._add_text(path, text) if text is not None else None

    def _add_text(self, path: Path, text: str) -> _Doc:
        rel = path.relative_to(self.root).as_posix()
        meta, body = _split_front(text)
        title = str(meta.get("title") or _extract_title(body, path.stem))
        date = _parse_date(meta.get("date")) or _parse_date(meta.get("updated"))
        if not date:
            m = _DATE_IN_NAME.search(path.stem)
            date = _parse_date(m.group(1)) if m else ""
        tags = meta.get("tags") or []
        tags = [str(t) for t in tags] if isinstance(tags, list) else [str(tags)]
        label = " ".join([title, path.stem, *tags])
        is_minutes_type = str(meta.get("type", "")).lower() == "minutes"
        minutes_prefix = self.minutes_dir.rstrip("/")
        in_minutes_dir = rel == minutes_prefix or rel.startswith(minutes_prefix + "/")
        if is_minutes_type or (
            _MINUTES.search(label) and in_minutes_dir and not _GUIDE_TEMPLATE.search(label)
        ):
            kind = "minutes"
        elif _WEEKLY.search(label) and not _GUIDE_TEMPLATE.search(label):
            kind = "weekly-plan"
        else:
            kind = "document"
        doc = _Doc(id=rel, path=path, title=title, body=body, meta=meta, date=date, kind=kind)
        doc.projects = self._projects_of(rel, meta, body)
        self._docs[rel] = doc
        self._index.add(rel, _index_text(doc), boost_text=" ".join([title, *tags]))
        return doc

    def _projects_of(self, rel: str, meta: dict, body: str) -> set[str]:
        found: set[str] = set()
        parts = rel.split("/")
        if len(parts) > 2 and parts[0] == self.projects_dir:
            found.add(parts[1])
        named = meta.get("project")
        candidates = named if isinstance(named, (list, tuple)) else [named]
        for candidate in candidates:
            if not isinstance(candidate, str):
                continue
            text = candidate.strip()
            if not text:
                continue
            if text in self._project_names:
                found.add(text)
                continue
            for pid, name in self._project_names.items():
                if text == name:
                    found.add(pid)
        for target in ([angled or bare for angled, bare in _LINK.findall(body)]
                + _LINK_DEF.findall(body) + _AUTOLINK.findall(body)
                + [m.group(1).split("|", 1)[0] for m in _WIKILINK.finditer(body)]):
            stripped = target.strip()
            if not stripped:
                continue
            try:
                absolute = urllib.parse.urlsplit(stripped)
            except ValueError:
                absolute = None
            if absolute is not None and (absolute.scheme or absolute.netloc):
                continue
            for pid in self._project_names:
                # ponytail: startswith-or-"/"-prefix keeps archive-projects/alpha/ out without a regex
                bare = f"{self.projects_dir}/{pid}"
                norm = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0]).strip().rstrip("/")
                if (norm == bare or norm.startswith(bare + "/")
                        or norm.endswith("/" + bare) or f"/{bare}/" in norm):
                    found.add(pid)
        return found

    def _home_doc(self, pid: str) -> _Doc | None:
        with self._lock:
            for name in ("Home.md", "index.md", "README.md"):
                doc = self._docs.get(f"{self.projects_dir}/{pid}/{name}")
                if doc:
                    return doc
            # Fall back to a case-insensitive match on the file name only, so
            # Home.MD / INDEX.MD count. The project directory components stay
            # exact because project ids are case-sensitive.
            prefix = f"{self.projects_dir}/{pid}/"
            by_name: dict[str, _Doc] = {}
            for doc_id in sorted(self._docs):
                if not doc_id.startswith(prefix):
                    continue
                rest = doc_id[len(prefix):]
                if "/" in rest:
                    continue
                by_name.setdefault(rest.lower(), self._docs[doc_id])
            for name in ("home.md", "index.md", "readme.md"):
                doc = by_name.get(name)
                if doc is not None:
                    return doc
        return None

    # ---------------------------------------------------------------- required
    def _group_of(self, doc_id: str) -> str:
        folders = doc_id.split("/")[:-1]
        depth = 2 if folders[:1] == [self.projects_dir] else 1
        return "/".join(folders[:depth])

    def search(self, query: str, limit: int = 8, project_id: str | None = None,
               per_group: int | None = None) -> SearchResult:
        if not isinstance(query, str) or not query.strip():
            raise InvalidInput("query must not be empty")
        limit = min(_coerce_limit(limit), MAX_SEARCH_LIMIT)
        if per_group is not None and (type(per_group) is not int or per_group < 1):
            raise InvalidInput(f"per_group must be a positive integer: {per_group!r}")
        if isinstance(project_id, str) and project_id == "":
            project_id = None
        if project_id is not None and not isinstance(project_id, str):
            raise InvalidInput(f"unknown project: {project_id!r}")
        if limit == 0:
            return {"hits": []}
        if self.selection is not None and not self.selection.available():
            return {"hits": [], "warning": "source_unreachable"}
        vector = warning = None
        if self.semantic is not None:
            try:
                vector = self.semantic.query_vector(query)
            except Unavailable:
                warning = "semantic_unavailable"
        try:
            with self._lock:
                hits, warning = self._search_locked(query, limit, project_id, per_group, vector, warning)
        except SourceUnreachable:
            return {"hits": [], "warning": "source_unreachable"}
        if self.selection is not None and not self.selection.available():
            return {"hits": [], "warning": "source_unreachable"}
        return {"hits": hits, "warning": warning} if warning else {"hits": hits}

    def _search_locked(self, query, limit, project_id, per_group, vector, warning):
        self._refresh_locked()
        if project_id is not None and project_id not in self._project_names:
            raise NotFound(f"unknown project: {project_id}")
        ranked = None
        if vector is not None:
            words = [doc_id for doc_id, _ in self._index.search(query, limit=len(self._docs))]
            try:
                found = self.semantic.rank(vector, query, self._search_texts_locked(), words)
                if found is None:
                    warning = "indexing"
                else:
                    ranked, pending = found
                    warning = "indexing" if pending else None
            except Unavailable:
                warning = "semantic_unavailable"
        if ranked is None:
            depth = len(self._docs) if project_id or per_group else limit
            ranked = [(doc_id, score, None) for doc_id, score in self._index.search(query, limit=depth)]
        hits = []
        taken: dict[str, int] = {}
        for doc_id, score, span in ranked:
            doc = self._sync_one_locked(doc_id)
            if doc is None:
                continue
            if project_id and project_id not in doc.projects:
                continue
            group = self._group_of(doc_id)
            if per_group and taken.get(group, 0) >= per_group:
                continue
            taken[group] = taken.get(group, 0) + 1
            hit = {"id": doc_id, "title": doc.title, "snippet": self._snippet(doc, query, span),
                   "score": score, "source": doc.kind}
            if doc.projects:
                if project_id in doc.projects:
                    hit["project_id"] = project_id
                else:
                    hit["project_id"] = sorted(doc.projects)[0]
            if group:
                hit["group"] = group
            hits.append(hit)
            if len(hits) >= limit:
                break
        return hits, warning

    def _search_texts_locked(self) -> dict[str, tuple[str, str]]:
        return {doc.id: (doc.title, _index_text(doc)) for doc in self._docs.values()}

    def update_index(self, should_stop: Callable[[], bool] = lambda: False, *,
                     on_documents: Callable[[int], None] = lambda total: None) -> dict:
        """Bring the meaning index up to date. Slow; call it away from queries. See `SemanticIndex.update`."""
        if self.semantic is None:
            return {"indexed": 0, "removed": 0, "failed": 0, "stopped": False}
        with self._lock:
            self._refresh_locked()
            texts = self._search_texts_locked()
        on_documents(len(texts))
        if self.selection is not None:
            return self.semantic.update(texts, lambda rel: Path(rel).suffix.lower() in HANGUL,
                                        lambda: should_stop() or not self.selection.available())
        unread: list[OSError] = []
        for _ in os.walk(self.root, onerror=unread.append):
            pass

        def gone(rel: str) -> bool:
            try:
                os.lstat(self.root / rel)
            except (FileNotFoundError, NotADirectoryError):
                return not unread and os.path.isdir(self.root)  # a dropped share reports "not found" too
            except OSError:
                pass
            return False

        return self.semantic.update(texts, gone, should_stop)

    def _snippet(self, doc: _Doc, query: str, span: tuple[int, int] | None = None) -> str:
        terms = set(tokenize(query))
        best, best_score = "", 0
        chunk = _index_text(doc)[span[0]:span[1]] if span else ""
        lines = (chunk or doc.body).splitlines()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            score = len(terms & set(index_tokens(line)))
            if score > best_score:
                best, best_score = line, score
        if not best and chunk:
            best = next((stripped for l in lines
                         if (stripped := l.strip()) and not stripped.startswith("#")), "")
        if not best:
            best = str(doc.meta.get("description") or "") or next(
                (stripped for l in doc.body.splitlines()
                 if (stripped := l.strip()) and not stripped.startswith("#")),
                "") or doc.title
        return best[:MAX_SNIPPET_CHARS]

    def get_document(self, id: str) -> Document:
        if not isinstance(id, str) or not id:
            raise NotFound(f"unknown document: {id!r}")
        try:
            with self._lock:
                if self.selection is not None:
                    doc = self._read_selected_locked(self.root / id)
                else:
                    self._refresh_locked()
                    doc = self._sync_one_locked(id) or self._docs.get(id)
                if doc is None:
                    raise NotFound("unknown document" if self.selection is not None else f"unknown document: {id}")
        except SourceUnreachable:
            raise NotFound("source unavailable") from None
        meta = {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v) for k, v in doc.meta.items()}
        out: Document = {"id": doc.id, "title": doc.title, "content": doc.body[:MAX_DOCUMENT_CHARS],
                         "source": doc.kind, "metadata": meta}
        if doc.date:
            out["date"] = doc.date
        return out

    def list_projects(self) -> ProjectList:
        if self.selection is not None:
            return {"projects": []}
        with self._lock:
            self._refresh_locked()
            projects = []
            for pid, name in sorted(self._project_names.items()):
                ref = {"id": pid, "name": name}
                home = self._home_doc(pid)
                if home and home.meta.get("status"):
                    ref["status"] = str(home.meta["status"])
                projects.append(ref)
        return {"projects": projects}

    def get_project(self, id: str) -> Project:
        if self.selection is not None:
            raise NotFound("unknown project")
        if not isinstance(id, str) or not id:
            raise NotFound(f"unknown project: {id!r}")
        with self._lock:
            self._refresh_locked()
            if id not in self._project_names:
                raise NotFound(f"unknown project: {id}")
            members = [d for d in list(self._docs.values()) if id in d.projects]
            home = self._home_doc(id)
            refs = [d for d in members if d.kind != "minutes" and d is not home]
            refs.sort(key=lambda d: (d.date, d.id), reverse=True)
            minutes = sorted((d for d in members if d.kind == "minutes"), key=lambda d: (d.date, d.id), reverse=True)
            out: Project = {
                "id": id,
                "name": self._project_names[id],
                "reference_documents": ([home.id] if home else []) + [d.id for d in refs[:20]],
                "past_minutes": [d.id for d in minutes[:10]],
                "reference_documents_total": (1 if home else 0) + len(refs),
                "past_minutes_total": len(minutes),
                "truncated": len(refs) > 20 or len(minutes) > 10,
            }
        if home and home.meta.get("description"):
            out["summary"] = str(home.meta["description"])[:MAX_SNIPPET_CHARS]
        return out

    # ---------------------------------------------------------------- optional
    def find_context_by_date(self, date: str, kind: str | None = None) -> ContextResult:
        try:
            day = dt.date.fromisoformat(date)
        except (TypeError, ValueError):
            raise InvalidInput(f"date must be YYYY-MM-DD: {date!r}") from None
        if kind is not None:
            if not isinstance(kind, str):
                raise InvalidInput(f"unknown kind: {kind!r}")
            kind = kind.strip().lower()
            if kind not in _VALID_DOC_KINDS:
                raise InvalidInput(f"unknown kind: {kind!r} (allowed: {', '.join(sorted(_VALID_DOC_KINDS))})")
        start = day - dt.timedelta(days=day.weekday())
        end = start + min(dt.timedelta(days=6), dt.date.max - start)
        try:
            with self._lock:
                self._refresh_locked()
                docs = []
                for d in list(self._docs.values()):
                    if not d.date or (kind and d.kind != kind):
                        continue
                    if start.isoformat() <= d.date <= end.isoformat():
                        if self.selection is not None and self._sync_one_locked(d.id) is None:
                            continue
                        docs.append({"id": d.id, "title": d.title, "date": d.date, "kind": d.kind})
        except SourceUnreachable:
            return {"documents": [], "warning": "source_unreachable"}
        if self.selection is not None and not self.selection.available():
            return {"documents": [], "warning": "source_unreachable"}
        docs.sort(key=lambda x: (x["date"], x["id"]))
        return {"documents": docs}

    def vocabulary(self, project_id: str | None = None, limit: int = 500,
                    include_misheard: bool = False) -> VocabularyResult:
        if isinstance(project_id, str) and project_id == "":
            project_id = None
        if project_id is not None and not isinstance(project_id, str):
            raise InvalidInput(f"unknown project: {project_id!r}")
        with self._lock:
            self._refresh_locked()
            if project_id is not None and project_id not in self._project_names:
                raise NotFound(f"unknown project: {project_id}")
            snapshot = sorted(self._project_names.items())
            knowledge = sorted(list(self._docs.values()), key=lambda d: d.id)
        if not self.read_only:
            self._ensure_migrated()
        entries: list[VocabularyEntry] = []
        for pid, name in snapshot:
            if project_id and pid != project_id:
                continue
            e: VocabularyEntry = {"canonical": name, "kind": "project", "aliases": [pid] if pid != name else [],
                                  "project_ids": [pid]}
            entries.append(e)
        seen_knowledge: dict[tuple[str, str], VocabularyEntry] = {}
        for d in knowledge:
            if d.id.startswith(f"{self.knowledge_dir}/"):
                if project_id and d.projects and project_id not in d.projects:
                    continue
                key = (d.title, "term")
                cur = seen_knowledge.get(key)
                if cur is None:
                    e_knowledge: VocabularyEntry = {"canonical": d.title, "kind": "term", "aliases": []}
                    if d.projects:
                        e_knowledge["project_ids"] = sorted(d.projects)
                    seen_knowledge[key] = e_knowledge
                    entries.append(e_knowledge)
                elif d.projects:
                    merged = sorted(set(cur.get("project_ids", [])) | set(d.projects))
                    if merged != cur.get("project_ids", []):
                        cur["project_ids"] = merged
        for e in self._learned():
            if project_id and e.get("project_ids") and project_id not in e["project_ids"]:
                continue
            entries.append(e)
        if not include_misheard:
            for e in entries:
                e.pop("misheard", None)
        return {"entries": entries[:_coerce_limit(limit)]}

    def _learned(self) -> list[VocabularyEntry]:
        merged: dict[tuple[str, str], VocabularyEntry] = {}
        # Identities already on the shared store, retired ones included: the
        # legacy backup file must not resurface them (a read-only adapter
        # never migrates, and a retired term stays retired).
        shared_records: list[dict] = []

        def add(e: object, *, from_legacy: bool = False) -> None:
            # ponytail: skip well-formed JSON with unexpected shape; vocabulary_learn already validates writes
            if not isinstance(e, dict):
                return
            canonical = e.get("canonical")
            kind = e.get("kind")
            if not isinstance(canonical, str) or not canonical.strip():
                return
            if not isinstance(kind, str):
                return
            report_kind = _kind_to_report(kind)
            if report_kind is None:
                return
            aliases = e.get("aliases", [])
            identity = {"canonical": canonical, "kind": _KIND_EN_TO_KO[report_kind],
                        "aliases": aliases if isinstance(aliases, list) else []}
            if from_legacy:
                if _find_merge_slot(shared_records, identity) is not None:
                    return
            else:
                # Preserve aliases and retired identities for the same rename
                # matching used by writes, in both directions. Alias overlap
                # alone does not make two different canonicals one identity.
                shared_records.append(identity)
            # Engine records retire individually; the shared store keeps them as
            # lines, so the connector must not resurface them.
            if isinstance(e.get("status"), str) and e["status"] == "retired":
                return
            misheard = e.get("misheard", [])
            if not isinstance(aliases, list) or not isinstance(misheard, list):
                return
            # The engine stores "projects"; the connector stores "project_ids".
            # Both are lists of project tags; read either, report project_ids.
            project_ids = e.get("project_ids", e.get("projects"))
            if project_ids is not None and not isinstance(project_ids, list):
                return
            key = (canonical, report_kind)
            cur = merged.setdefault(key, {"canonical": canonical, "kind": report_kind, "aliases": [], "misheard": []})
            for f in ("aliases", "misheard"):
                combined = list(cur.get(f, []) or []) + list(e.get(f, []) or [])
                cur[f] = sorted(_clean_variants(combined, canonical))
            if project_ids:
                cur["project_ids"] = sorted(set(cur.get("project_ids", [])) | set(str(p) for p in project_ids))

        if self._vocab_file.exists():
            lines = self._vocab_file.read_bytes().split(b"\n")
            # Only the final, unterminated record can be a torn append; every
            # newline-terminated record must decode and parse strictly.
            tail = lines.pop()
            for line in lines:
                if line.strip():
                    add(json.loads(line.decode("utf-8")))
            if tail.strip():
                try:
                    e = json.loads(tail.decode("utf-8"))
                except ValueError:  # JSONDecodeError and UnicodeDecodeError
                    return list(merged.values())
                add(e)
        # Legacy backup for upgrades opened read-only: visible without writing.
        # Writable adapters migrate instead (vocabulary() runs _ensure_migrated
        # first), and migrated entries are shadowed above, so nothing doubles.
        if self._legacy_vocab_file.exists():
            try:
                legacy_raw = self._legacy_vocab_file.read_bytes()
            except OSError:
                return list(merged.values())
            for line in legacy_raw.split(b"\n"):
                if not line.strip():
                    continue
                try:
                    add(json.loads(line.decode("utf-8")), from_legacy=True)
                except ValueError:
                    continue
        return list(merged.values())

    def _repair_vocab_tail(self) -> None:
        """Ensure the log ends on a record boundary before appending (lock held)."""
        raw = self._vocab_file.read_bytes() if self._vocab_file.exists() else b""
        if not raw or raw.endswith(b"\n"):
            return
        cut = raw.rfind(b"\n") + 1
        try:
            json.loads(raw[cut:].decode("utf-8"))
        except ValueError:
            # Torn record: drop it so the next append starts a clean line.
            with self._vocab_file.open("r+b") as fh:
                fh.truncate(cut)
        else:
            with self._vocab_file.open("ab") as fh:
                fh.write(b"\n")

    def _store_records_locked(self, incoming: list[dict]) -> None:
        """Merge records into the shared glossary.jsonl (caller holds the
        glossary lock and self._lock).

        One line per (canonical, kind) identity, merged with the engine's
        source/status rules, so a later engine upsert sees a single record
        and retires (or promotes) the whole identity. Unparseable lines are
        preserved verbatim — merging never deletes what it cannot parse.
        Retries are therefore idempotent: re-merging changes nothing.
        """
        self._repair_vocab_tail()
        items: list[tuple[str, object]] = []  # ("rec", dict) | ("raw", bytes)
        if self._vocab_file.exists():
            for line in self._vocab_file.read_bytes().split(b"\n"):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line.decode("utf-8"))
                except ValueError:  # JSONDecodeError and UnicodeDecodeError
                    items.append(("raw", line))
                    continue
                items.append(("rec", rec) if isinstance(rec, dict) else ("raw", line))
        slots = [rec for tag, rec in items if tag == "rec"]
        for inc in incoming:
            slot = _find_merge_slot(slots, inc)
            if slot is None:
                fresh = dict(inc)
                slots.append(fresh)
                items.append(("rec", fresh))
            else:
                _merge_record(slot, inc)
        data = b"\n".join(
            val if tag == "raw" else json.dumps(val, ensure_ascii=False).encode("utf-8")
            for tag, val in items
        ) + b"\n"
        _atomic_write_bytes(self._vocab_file, data)

    def vocabulary_learn(self, entries: list[VocabularyEntry], source: str = "learned") -> LearnResult:
        if isinstance(entries, str) or not isinstance(entries, (list, tuple)):
            raise InvalidInput("entries must be a list")
        if source not in _GLOSSARY_SOURCES:
            raise InvalidInput(f"unknown source: {source!r} (allowed: {', '.join(_GLOSSARY_SOURCES)})")
        accepted, rejected = [], []
        for e in entries:
            if not isinstance(e, dict):
                rejected.append({"canonical": "", "reason": "entry must be an object"})
                continue
            canonical = str(e.get("canonical", "")).strip()
            storage_kind = _kind_to_storage(e.get("kind")) if isinstance(e.get("kind"), str) else None
            if not canonical:
                rejected.append({"canonical": canonical, "reason": "empty canonical"})
            elif storage_kind is None:
                rejected.append({"canonical": canonical, "reason": f"unknown kind: {e.get('kind')}"})
            else:
                aliases_raw = e.get("aliases", [])
                misheard_raw = e.get("misheard", [])
                project_raw = e.get("project_ids", e.get("projects"))
                if not isinstance(aliases_raw, list) or not isinstance(misheard_raw, list):
                    rejected.append({"canonical": canonical, "reason": "aliases and misheard must be lists"})
                    continue
                if project_raw is not None and not isinstance(project_raw, list):
                    rejected.append({"canonical": canonical, "reason": "project_ids must be a list"})
                    continue
                # The line format stays readable by the engine's GlossaryStore:
                # Korean kind, "projects" plus the connector's "project_ids"
                # (adding fields is fine), and a confirmed status so the entry
                # is visible to both sides' primary read APIs.
                rec = {"canonical": canonical, "kind": storage_kind, "source": source,
                       "status": "confirmed",
                       "aliases": _clean_variants(aliases_raw, canonical),
                       "misheard": _clean_variants(misheard_raw, canonical)}
                if project_raw:
                    projects = [str(p) for p in project_raw]
                    rec["project_ids"] = projects
                    rec["projects"] = projects
                accepted.append(rec)
        if accepted:
            if not self.read_only:
                self._ensure_migrated()
            with self._lock:
                handle = self._glossary_lock()
                try:
                    self._store_records_locked(accepted)
                finally:
                    self._glossary_unlock(handle)
        return {"accepted": len(accepted), "rejected": rejected}

    def _glossary_lock(self):
        """Write lock shared with the engine (#192/#310).

        The engine's GlossaryStore locks <glossary_dir>/glossary.lock with the
        same protocol, so holding it here serializes connector writes against
        engine rewrites when both point at the same directory. Files are only
        created when actually writing (reads and read-only adapters never
        create them).
        """
        self._glossary_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self._glossary_dir / _GLOSSARY_LOCK, "a+b")
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                raise OSError("파일 잠금을 지원하지 않는 환경이라 단어집 쓰기를 중단한다")
        except Exception:
            try:
                handle.close()
            except OSError:
                pass
            raise
        return handle

    @staticmethod
    def _glossary_unlock(handle) -> None:
        if handle is None:
            return
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def _legacy_fingerprint(self) -> str | None:
        try:
            st = self._legacy_vocab_file.stat()
        except OSError:
            return None
        return f"{st.st_mtime_ns}:{st.st_size}"

    def _migration_done(self, fingerprint: str) -> bool:
        """True once this legacy input has migrated into this destination.

        The marker is bound to the resolved glossary directory as well as the
        legacy fingerprint: reopening the same knowledge base with a different
        destination (e.g. `--glossary-dir` pointing at the engine's store)
        migrates there too. Markers from before this binding carry no
        directory and never count as done — the merge below makes that single
        re-migration a no-op.
        """
        try:
            raw = self._migration_marker.read_text(encoding="utf-8")
        except OSError:
            return False
        try:
            marker = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(marker, dict):
            return False
        return (marker.get("fingerprint") == fingerprint
                and marker.get("glossary_dir") == str(self._glossary_dir))

    def _ensure_migrated(self) -> None:
        """Move legacy .realminute/vocabulary.jsonl entries into the shared
        glossary.jsonl once per destination, as tentative, without rewriting
        confirmed entries.

        Merging keeps one line per identity, so the check, the merge and the
        marker all happen while holding the shared lock: two adapters racing
        the same legacy file migrate it once, and a lost marker (or a crash
        after the merge) retries without duplicating anything. The old file
        is kept as a backup. Migration failures never fail the caller.
        """
        fingerprint = self._legacy_fingerprint()
        if fingerprint is None or self._migration_done(fingerprint):
            return
        try:
            records = self._read_legacy_records()
        except OSError as exc:
            warnings.warn(f"skipping vocabulary migration: {exc}", stacklevel=2)
            return
        if not records:
            self._write_migration_marker(fingerprint, 0)
            return
        try:
            with self._lock:
                handle = self._glossary_lock()
                try:
                    if self._migration_done(fingerprint):
                        return
                    self._store_records_locked(records)
                    self._write_migration_marker(fingerprint, len(records))
                finally:
                    self._glossary_unlock(handle)
        except OSError as exc:
            warnings.warn(f"skipping vocabulary migration: {exc}", stacklevel=2)
            return

    def _read_legacy_records(self) -> list[dict]:
        """Legacy lines → tentative glossary records. Malformed lines are
        skipped; unknown kinds are skipped; an invalid stored source falls back
        to "learned"."""
        raw = self._legacy_vocab_file.read_bytes()
        out: list[dict] = []
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                e = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            canonical = e.get("canonical")
            if not isinstance(canonical, str) or not canonical.strip():
                continue
            storage_kind = _kind_to_storage(e.get("kind")) if isinstance(e.get("kind"), str) else None
            if storage_kind is None:
                continue
            aliases = e.get("aliases", [])
            misheard = e.get("misheard", [])
            if not isinstance(aliases, list):
                aliases = []
            if not isinstance(misheard, list):
                misheard = []
            project_raw = e.get("project_ids", e.get("projects"))
            projects = [str(p) for p in project_raw] if isinstance(project_raw, list) else []
            source = e.get("source")
            if source not in _GLOSSARY_SOURCES:
                source = "learned"
            rec = {"canonical": canonical.strip(), "kind": storage_kind,
                   "source": source, "status": "tentative",
                   "aliases": _clean_variants(aliases, canonical),
                   "misheard": _clean_variants(misheard, canonical),
                   "evidence": {"migrated_from": _LEGACY_VOCAB_FILE}}
            if projects:
                rec["project_ids"] = projects
                rec["projects"] = projects
            out.append(rec)
        return out

    def _write_migration_marker(self, fingerprint: str, count: int) -> None:
        try:
            self._migration_marker.parent.mkdir(parents=True, exist_ok=True)
            self._migration_marker.write_text(
                json.dumps({"fingerprint": fingerprint, "migrated": count,
                            "glossary_dir": str(self._glossary_dir)}),
                encoding="utf-8")
        except OSError as exc:
            warnings.warn(f"skipping vocabulary migration marker: {exc}", stacklevel=2)

    def _find_on_disk_by_fingerprint(self, session_id: object, version: object,
                                       source_sha256: object, project_id: object = None) -> list[str]:
        """Ids of destination files with the same publication fingerprint (lock held).

        Reads current front matter from the destination folder instead of trusting
        the in-memory index, so a file written but not yet indexed (interrupted
        post-write `_add`) is still found on retry.
        """
        if session_id is None or version is None or source_sha256 is None:
            return []
        want = (str(session_id), str(version), str(source_sha256), str(project_id or ""))
        folder = self.root / self.minutes_dir
        if not folder.is_dir():
            return []
        found = []
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or path.suffix.lower() != ".md":
                continue
            if not self._within_root(path):
                continue
            rel = path.relative_to(self.root).as_posix()
            if any(part.startswith(".") for part in rel.split("/")):
                continue
            text = _read_markdown(path)
            if text is None:
                continue
            meta, _ = _split_front(text)
            if meta.get("session_id") is None or meta.get("version") is None \
                    or meta.get("source_sha256") is None:
                continue
            if (str(meta.get("session_id")), str(meta.get("version")),
                    str(meta.get("source_sha256")), str(meta.get("project") or "")) == want:
                found.append(path.relative_to(self.root).as_posix())
        return sorted(found)

    def publish_minutes(self, title: str, content: str, date: str, project_id: str | None = None,
                        metadata: dict | None = None) -> PublishResult:
        if not isinstance(title, str) or not title.strip() \
                or not isinstance(content, str) or not content.strip():
            raise InvalidInput("title and content must not be empty")
        try:
            dt.date.fromisoformat(date)
        except (TypeError, ValueError):
            raise InvalidInput(f"date must be YYYY-MM-DD: {date!r}") from None
        if isinstance(project_id, str) and project_id == "":
            project_id = None
        if project_id is not None and not isinstance(project_id, str):
            raise InvalidInput(f"unknown project: {project_id!r}")
        if metadata is not None and not isinstance(metadata, dict):
            raise InvalidInput(f"metadata must be an object: {metadata!r}")
        if project_id is not None and project_id not in self._project_names:
            self._ensure_fresh()
            if project_id not in self._project_names:
                raise NotFound(f"unknown project: {project_id}")
        else:
            self._ensure_fresh()
        slug = re.sub(r"[^0-9A-Za-z가-힣]+", "-", title).strip("-")[:60] or "minutes"
        folder = self.root / self.minutes_dir
        with self._lock:
            self._refresh_locked()
            meta_in = metadata or {}
            # The destination folder is the source of truth: the index can be stale
            # (interrupted post-write `_add`) or list a file that is gone. A failed
            # scan raises (fail closed) instead of acknowledging or writing blindly.
            combined = self._find_on_disk_by_fingerprint(
                meta_in.get("session_id"), meta_in.get("version"),
                meta_in.get("source_sha256"), project_id)
            if len(combined) > 1:
                raise ValueError(
                    "ambiguous publication fingerprint: "
                    f"{len(combined)} documents share the same session/version/source; "
                    "manual verification required")
            if combined:
                rel = combined[0]
                disk_path = self.root / rel
                expected = _minutes_file_text(title, content, date, project_id, meta_in)
                current = _read_markdown(disk_path)
                if current is None:
                    raise ValueError(f"published file is not readable text: {rel}")
                if current != expected:
                    # Fingerprint matches but content does not (torn write or
                    # stale file): repair in place instead of acknowledging it.
                    _atomic_write_text(disk_path, expected)
                    try:
                        doc = self._add(disk_path)
                    except OSError:
                        # The replacement is on disk but the cache still holds
                        # the stale body: drop it so the next retry refreshes
                        # from disk instead of acknowledging cached content.
                        self._docs.pop(rel, None)
                        self._index.remove(rel)
                        raise
                    assert doc is not None  # just written as utf-8
                elif rel not in self._docs:
                    try:
                        doc = self._add(disk_path)
                    except OSError:
                        # The file is on disk but unavailable: drop any partial
                        # cache entry so the next retry refreshes from disk
                        # instead of acknowledging an unindexed document.
                        self._docs.pop(rel, None)
                        self._index.remove(rel)
                        raise
                    assert doc is not None  # just read from disk as utf-8
                sig = self._stat_sig(disk_path)
                if sig is not None:
                    self._mtimes[rel] = sig
                return {"id": rel}
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{date}_{slug}.md"
            n = 2
            while path.exists():
                path = folder / f"{date}_{slug}-{n}.md"
                n += 1
            text = _minutes_file_text(title, content, date, project_id, meta_in)
            _atomic_write_text(path, text)
            doc = self._add(path)
            assert doc is not None  # just written as utf-8
            sig = self._stat_sig(path)
            if sig is not None:
                self._mtimes[doc.id] = sig
        return {"id": doc.id}

    def unpublish_minutes(self, session_id: str, known_ids: list[str], keep_dir: str | Path,
                          only_known: bool = False) -> dict:
        """Move this session's readable markdown documents under the root into `keep_dir`; with `only_known`,
        only `known_ids`. With state `removed`, `missing` lists known ids whose removal could not be confirmed.
        Not an MCP tool.
        """
        if self.read_only:
            return {"state": "manual", "ids": [], "missing": list(known_ids), "error": ""}
        keep, known = Path(keep_dir), list(dict.fromkeys(str(k) for k in known_ids))
        moved: list[str] = []
        with self._lock:
            try:
                for path in _walk_markdown(self.root):
                    rel = path.relative_to(self.root).as_posix()
                    if (only_known and rel not in known) or not self._within_root(path) \
                            or _front_session(path) != session_id:
                        continue
                    data = path.read_bytes()
                    target, n = keep / rel, 2
                    while target.exists() and target.read_bytes() != data:
                        target, n = (keep / rel).with_name(f"{path.stem}-{n}{path.suffix}"), n + 1
                    if not target.exists():
                        _atomic_write_bytes(target, data)
                    if target.read_bytes() != data:
                        raise OSError(f"copy does not match: {rel}")
                    path.unlink()
                    self._remove_locked(rel)
                    moved.append(rel)
                kept = [path.relative_to(keep).as_posix() for path in _walk_markdown(keep)
                        if _front_session(path) == session_id] if keep.is_dir() else []
                found = set(moved) | set(kept)
                gone, blocked = [], []
                for rel in (k for k in known if k not in found):
                    path = self.root / rel
                    (blocked if os.path.lexists(path) and (not self._within_root(path)
                                                           or _front_session(path) is None) else gone).append(rel)
            except OSError as exc:
                return {"state": "failed", "ids": moved, "missing": [], "error": str(exc)}
        renamed = 0 if only_known else len(found - set(known))
        return {"state": "removed", "ids": moved, "missing": blocked + gone[renamed:], "error": ""}
