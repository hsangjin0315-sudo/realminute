import json
from json.decoder import WHITESPACE
import logging
from pathlib import Path
import re
import unicodedata
from typing import Callable, NamedTuple

from realminute import desktop_authoring
from realminute.meeting_info import PARTICIPANTS_PLANNED
from realminute.minutes_header import apply_info_header, roster_evidence
from realminute.failure_cause import public_error
from realminute.fileio import read_session_text, require_session_folders, write_session_text
from realminute.job import (PENDING_QUESTIONS_FILENAME, collect_minutes_outputs, host_org_clause,
                            next_minutes_version, sha256_text, validate_minutes_text, version_reference_sources)
from realminute.share_brief import ResponseShareBrief, SHARE_BRIEF_MAX_CHARS, clean_share_brief

log = logging.getLogger(__name__)

Complete = Callable[[str, str, Callable[[], bool]], str]


def _attended(person: str, evidence: str, attending: set[str]) -> bool:
    if not person:
        return False
    name = re.escape(person.split()[0])
    who = rf"(?<!\w){name}(?:[ \t]*(?:팀장|과장|대리|부장|대표|차장|씨|님))?"
    if re.search(rf"{who}[ \t]*[:：]?[ \t]*[（(]?[ \t]*(?:불참|결석|미참석)", evidence):
        return False
    if person.split()[0] in attending:
        return True
    return bool(re.search(
        rf"(?m)^(?:[-*][ \t]*)?(?:\[[^\]\n]+\][ \t]*)?{who}[ \t]*[:：][ \t]*\S"
        rf"|{who}(?:은|는|이|가)?[ \t]*(?:회의에[ \t]*)?참석(?:했|하였|중|함)"
        rf"|(?:^|저는\s+|안녕하세요[,.! ]+){name}입니다(?:[.!?\s]|$)", evidence))


_REVISE = (
    "<기존 회의록>을 바탕으로 <수정 요청>이 요구한 부분만 고쳐 회의록 전체를 출력합니다. "
    "<수정 요청>은 이 작업을 누른 사용자의 지시입니다. 요청하지 않은 내용과 구조는 그대로 둡니다. "
    "<이전 수정 요청>과 어긋나면 이번 요청을 따릅니다."
)
_ANSWER = (
    "<확인 답변>과 <추가 설명>을 반영해 회의록 전체를 출력합니다. <기존 회의록>이 있으면 그것을 바탕으로 합니다. "
    "답으로 풀린 `(확인 필요)`는 확정값으로 고치고 답하지 않은 항목은 `(확인 필요)`로 둡니다."
)
_REVIEW = (
    "<기존 회의록>을 아래 검토 점검표로 원문과 대조해 고친 회의록 전체를 출력합니다. 점검표의 파일 저장·보고 절차는 건너뜁니다. "
    "<확인 답변>과 <이전 수정 요청>을 반영한 대목은 되돌리지 않습니다. 고칠 것이 없으면 그대로 출력합니다."
)


EXTERNAL_MARK = "<<<외부제출형>>>"
QUESTIONS_MARK = "<<<확인 질문>>>"
SHARE_BRIEF_MARK = "<<<공유 요약>>>"
_SHARE_BRIEF = (
    f"공유할 근거가 충분하면 확인 질문 뒤에 `{SHARE_BRIEF_MARK}`만 있는 줄과 "
    f"{SHARE_BRIEF_MAX_CHARS}자 이하의 공유문을 JSON 문자열 하나로 출력합니다. "
    "이 경우 확인 질문은 마지막이 아닙니다. 공유문은 본문이나 외부제출형에 섞지 않습니다. "
    "확정된 결정과 보류·미확인 사항을 구분하고 전사·메모·첨부에 명시된 담당자와 기한만 적습니다. "
    "근거가 부족하면 공유문과 그 구분 줄을 생략합니다."
)
_EXTERNAL = (
    f"회의록 뒤에 `{EXTERNAL_MARK}`만 있는 줄을 쓰고, 그 아래에 같은 회의의 외부제출형 문서 전체를 출력합니다."
)
_ASK = (
    "회의의 핵심 판단을 바꾸고 사용자만 답할 수 있는 항목이 있으면 중요도순으로 최대 3건 묻습니다. "
    f"마지막에 `{QUESTIONS_MARK}`만 있는 줄을 쓰고, 그 아래에 "
    '[{"question": "…", "context": "본문 위치와 현재 기재 내용", "suggested_answer": "…"}] 형식의 JSON 배열을 씁니다. '
    "suggested_answer는 근거가 있을 때만 씁니다. 물을 것이 없으면 빈 배열 []을 씁니다."
)


class CompanyRun(NamedTuple):
    searches: bool
    project: str = ""
    external: bool = False


_OPEN_FENCE = re.compile(r"^[ \t]*```[^\n]*\n")
_CLOSE_FENCE = re.compile(r"^[ \t]*```[ \t]*(?:\n|$)")
_LINE_BREAKS = re.compile(r"^(?:[ \t]*\n)+")
_BLANK_LINES = re.compile(r"^(?:[ \t]*\n)*")
_BRIEF_LINE = re.compile(rf"^{re.escape(SHARE_BRIEF_MARK)}[ \t]*\n(.*)$", re.DOTALL)


def _sectioned(answer: str, *, share_brief: bool) -> tuple[str, str, list[dict] | None, str]:
    marks = f"{re.escape(EXTERNAL_MARK)}|{re.escape(QUESTIONS_MARK)}"
    if share_brief:
        answer = answer.replace("\r\n", "\n").replace("\r", "\n")
    body, *rest = re.split(rf"^[ \t]*({marks})[ \t]*$", answer, flags=re.MULTILINE)
    found = dict(zip(rest[::2], rest[1::2]))
    asked = found.get(QUESTIONS_MARK)
    brief = ""
    if share_brief and asked is not None:
        questions, brief = _brief_questions(asked)
    else:
        questions = _questions(asked) if asked is not None else None
    return body, found.get(EXTERNAL_MARK, ""), questions, brief


def _asked_questions(listed: list) -> list[dict]:
    asked = [item for item in listed if isinstance(item, dict) and str(item.get("question") or "").strip()][:3]
    return [{**{key: str(item[key]) for key in ("question", "context", "suggested_answer") if item.get(key)},
             "id": f"q{number}"} for number, item in enumerate(asked, 1)]


def _brief_questions(section: str) -> tuple[list[dict] | None, str]:
    text = section.lstrip()
    fence = _OPEN_FENCE.match(text)
    start = WHITESPACE.match(text, fence.end()).end() if fence else 0
    try:
        listed, end = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return None, ""
    if not isinstance(listed, list):
        return None, ""
    questions = _asked_questions(listed)
    tail = text[end:]
    line = _LINE_BREAKS.match(tail)
    if not line:
        return questions, ""
    tail = tail[line.end():]
    if fence:
        close = _CLOSE_FENCE.match(tail)
        if not close:
            return questions, ""
        tail = tail[close.end():]
        tail = tail[_BLANK_LINES.match(tail).end():]
    marker = _BRIEF_LINE.match(tail)
    return questions, _response_share_brief(marker.group(1)) if marker else ""


def _questions(section: str) -> list[dict] | None:
    try:
        listed = json.loads(desktop_authoring.plain_markdown(section))
    except ValueError:
        return None
    if not isinstance(listed, list):
        return None
    return _asked_questions(listed)


def _response_share_brief(section: str) -> str:
    tail = section.strip()
    if not tail.startswith('"'):
        return ""
    try:
        brief = clean_share_brief(json.loads(tail)) or ""
        brief.encode("utf-8")
    except ValueError:
        return ""
    return brief


def _answered(meeting_meta) -> str:
    return "\n".join((f"- 질문: {item['question']}\n  답: {item['answer']}" if item.get("question")
                      else f"- 답: {item['answer']}")
                     for item in meeting_meta.get("confirmed_answers") or []
                     if isinstance(item, dict) and item.get("answer"))


def _requested(meeting_meta) -> str:
    return "\n".join(f"- {text}" for text in meeting_meta.get("user_requests") or [] if str(text).strip())


# shortcut: the cut check only sees an old line cut mid-word; a cut between words or in new text passes.
_KEPT_LENGTH = 0.6
_TAG = re.compile(rf"</?\s*(?:{desktop_authoring.SECTION_TAGS})\s*>")
_NO_CHANGE = re.compile(r"[\W_]*수정\s*(?:사항\s*)?없음[\W_]*")


def _sections(minutes: str) -> list[tuple[str, str]]:
    parts = re.split(r"^##[ \t]+(.+?)[ \t]*$", minutes, flags=re.MULTILINE)
    return [(name, body.strip()) for name, body in zip(parts[1::2], parts[2::2])]


def _heading(minutes: str) -> str:
    found = re.search(r"^#[ \t]+(.+?)[ \t]*$", minutes, flags=re.MULTILINE)
    return found.group(1).strip() if found else ""


_DATED_ACTION = re.compile(
    r"(?P<owner>[가-힣]{2,5})(?: (?:씨|님|팀장|담당자))?(?:이|가|께서) "
    r"(?:\d{4}년 )?(?P<date>\d{1,2}월 \d{1,2}일)까지 "
    r"(?P<object>[가-힣A-Za-z0-9]{1,24})(?:을|를) (?P<verb>[가-힣]{2,8})합니다\.")
_QUOTED = re.compile(r'["“]([^"“”\n]+)["”]')
_DECISION = re.compile(
    r"(?:(?:오늘 )?회의에서 )?([가-힣A-Za-z0-9]{1,24} [가-힣]{2,8})(?:을|를) (?:결정|확정)했습니다\.")
_SEGMENT = re.compile(r"\*\*\[[^\]]+\] [\d:]+ ~ [\d:]+\*\*")
_CLOSING = re.compile(r"(?:감사합니다|고맙습니다|수고하셨습니다|회의를 마치겠습니다)[.!]?")
_CHANGE = re.compile(
    r"(.+?)(?:은|는|을|를|만)?\s*(?:(?:모두|전부)\s+)?"
    r"(?:(?:보류|취소|유보|철회)|(?:기한|일정)을 \d{1,2}월 \d{1,2}일로 정정)합니다\.")


def _confirmed_actions(transcript: str) -> list[re.Match]:
    groups: dict[str, list[re.Match]] = {}
    details: dict[str, list[str]] = {}
    excluded = set()
    current = None
    for line in map(str.strip, transcript.splitlines()):
        if not line or _SEGMENT.fullmatch(line) or _CLOSING.fullmatch(line):
            continue
        decision = _DECISION.fullmatch(line)
        if decision:
            current = decision[1]
            groups.setdefault(current, [])
            details.setdefault(current, [])
            continue
        change = _CHANGE.fullmatch(line)
        if change:
            subjects = set(re.split(r"(?:와|과|,|\s및)\s+", change[1]))
            if not subjects.issubset(groups):
                return []
            excluded.update(subjects)
            continue
        if not current:
            return []
        action = _DATED_ACTION.fullmatch(line)
        if action:
            topic = f"{action['object']} {action['verb']}"
            if topic not in groups:
                return []
            groups[topic].append(action)
        else:
            details[current].append(line)

    confirmed = []
    for topic, actions in groups.items():
        if len(actions) != 1:
            if details[topic]:
                return []
            continue
        action = actions[0]
        owner, date = action["owner"], action["date"]
        if any(line != f"담당자는 {owner}입니다." and not _matching_deadline(line, date) for line in details[topic]):
            return []
        if topic not in excluded:
            confirmed.append(action)
    return confirmed


def _matching_deadline(line: str, date: str, *, truncated_only: bool = False) -> bool:
    field = re.fullmatch(rf"([가-힣]{{2}})(?:은|는) {date}입니다\.", line)
    labels = ("기한", "마감")
    if not field or (truncated_only and field[1] in labels):
        return False
    label = unicodedata.normalize("NFD", field[1])
    return any(unicodedata.normalize("NFD", key).startswith(label) for key in labels)


def _omit_redundant_details(minutes: str, action: re.Match, previous: str, *, single_topic: bool) -> str:
    sections = re.split(r"(?m)^(?=## )", minutes)
    owner, date, obj, verb = action.groups()
    protected = {line.strip() for line in previous.splitlines()}
    topic = f"{obj} {verb}"
    assignments = {f"- {action[0]}", f"- 후속 업무: {action[0]}"}

    def redundant(line: str) -> bool:
        if not line.startswith("- ") or line.rstrip() in protected:
            return False
        detail = line[2:].strip()
        if re.fullmatch(rf"참석자\s*[:：]\s*담당자는 {owner}입니다\.", detail):
            return True
        return _matching_deadline(detail, date, truncated_only=True)

    for index, section in enumerate(sections):
        heading, _, body = section.partition("\n")
        shared = single_topic and heading.strip() == "## 주요 결정사항 및 합의사항"
        if heading.strip() != f"## {topic}" and not shared:
            continue
        summary = re.split(r"(?m)^(?:### |- 발언:|```)", body, maxsplit=1)[0]
        lines = summary.splitlines(keepends=True)
        other = [line.rstrip() for line in lines if line.strip() and not redundant(line)]
        if other and other[0].startswith(("- 합의한 결정: ", "- 결정: ")):
            decision = other[0].partition(": ")[2]
            match = _DECISION.fullmatch(decision)
            if decision in {f"{topic} 결정", f"{topic} 확정"} or (match and match[1] == topic):
                other.pop(0)
        if len(other) != 1 or other[0] not in assignments:
            continue
        kept = "".join(line for line in lines if not redundant(line))
        sections[index] = heading + "\n" + kept + body[len(summary):]
    return "".join(sections)


def _restore_summary(minutes: str, transcript: str, *, auto_title: bool, previous: str = "") -> str:
    if auto_title and _heading(minutes) in {"회의", "회의 주제", "회의록"}:
        purpose = re.search(r"(?m)^- 목적: ([가-힣A-Za-z0-9 ]{2,60}) (결정|확정|논의|검토)$", minutes)
        if purpose:
            topic, verb = purpose.groups()
            if re.search(rf"(?<!\w){re.escape(topic)}(?:을|를) {verb}(?:했습니다|하였습니다|합니다)\.", transcript):
                minutes = re.sub(r"(?m)^# .+$", f"# {topic} {verb}", minutes, count=1)

    actions = _confirmed_actions(transcript)
    if not actions:
        return minutes
    topics = {match[1] for line in transcript.splitlines() if (match := _DECISION.fullmatch(line.strip()))}
    for action in actions:
        minutes = _restore_assignment(minutes, action)
        minutes = _omit_redundant_details(minutes, action, previous, single_topic=len(topics) == 1)
    return minutes


def _restore_assignment(minutes: str, action: re.Match) -> str:
    statement = action[0]
    if _QUOTED.findall(minutes).count(statement) != 1:
        return minutes
    owner, date, obj, verb = action.groups()
    topic = f"{obj} {verb}"
    month, day = map(int, re.findall(r"\d+", date))
    numeric = rf"(?<!\d)0?{month}\s*[./-]\s*0?{day}(?!\d)"
    sections = _sections(minutes)
    for heading, body in sections:
        unquoted = _QUOTED.sub("", body)
        if heading != topic and not (obj in unquoted and verb in unquoted):
            continue
        if owner in unquoted and (date in unquoted or re.search(numeric, unquoted)):
            return minutes
        for item in re.split(r"(?m)^(?=- )", unquoted):
            if (heading == topic or (obj in item and verb in item)) and (owner in item or date in item):
                return minutes

    for heading, body in sections:
        if statement not in _QUOTED.findall(body):
            continue
        single = (len(sections) == 2 and sections[0][0] == "회의 개요"
                  and heading in {"주요 내용", "주요 결정사항 및 합의사항"}
                  and re.search(rf"(?m)^- 목적: {topic} (?:결정|확정)$", sections[0][1]))
        if heading != topic and not single:
            return minutes
        blocks = list(re.finditer(r"(?m)^(?:### 발언|- 발언:)[ \t]*$", body))
        if len(blocks) != 1:
            return minutes
        block = blocks[0]
        for line in body[:block.start()].splitlines():
            if line.strip() and not re.fullmatch(rf"- (?:합의한 )?결정: {topic} (?:결정|확정)", line.strip()):
                return minutes
        if re.search(r"(?m)^#{1,6} ", body[block.end():]):
            return minutes
        if statement not in _QUOTED.findall(body[block.end():]):
            return minutes
        offset = minutes.index(body) + block.start()
        return minutes[:offset] + f"- 후속 업무: {statement}\n" + minutes[offset:]
    return minutes


def _damaged(minutes: str, base: str, *, keeps_content: bool) -> bool:
    """Whether an answer that ended normally still is not a whole new version of `base`.

    `keeps_content` is off for a revision, where the user may ask to drop or rename a section.
    """
    minutes, base = minutes.strip(), base.strip()
    old_lines = [line.rstrip() for line in base.splitlines()]
    last = minutes.splitlines()[-1].rstrip()
    sections, old_sections = _sections(minutes), _sections(base)
    if base.startswith("#") and not minutes.startswith("#"):
        return True
    if set(_TAG.findall(minutes)) - set(_TAG.findall(base)):
        return True
    if "```" in minutes and "```" not in base:
        return True
    if any(line.startswith(('[{', '{"')) and line not in old_lines for line in minutes.splitlines()):
        return True
    if last not in old_lines:
        if _NO_CHANGE.fullmatch(last):
            return True
        if any(old.startswith(last) and len(old) > len(last) and old[len(last)].isalnum() for old in old_lines):
            return True
    if {name for name, body in sections if not body} - {name for name, body in old_sections if not body}:
        return True
    return keeps_content and (
        bool({name for name, _ in old_sections} - {name for name, _ in sections})
        or len(minutes) < len(base) * _KEPT_LENGTH)


class TextRunner:
    """A finished run adds one new version, written only after the answer arrived whole, so a run that
    stops or fails leaves the meeting's minutes as they were. `reference` is sent as given, so the caller
    passes only excerpts it may send.
    """

    reported_only = True

    def __init__(self, complete: Complete, reviewer: "TextRunner | None" = None, *, sends_sourced_base: bool = False,
                 response_share_brief: bool = False, team_document: bool = False):
        self.team_document = team_document
        self.complete = complete
        self.reviewer = reviewer
        self.sends_sourced_base = sends_sourced_base
        self.response_share_brief = response_share_brief

    def draft(self, bundle_path, meeting_meta, session_dir, *, memo="", participants="", reference="",
              memo_only_reason=None, should_cancel=None, attachments="", note="", company=None):
        """Write a first or fresh version and answer in the shape `run` answers."""
        source = "메모" if memo_only_reason else "녹취"
        if memo_only_reason and not (memo.strip() or participants.strip()):
            return {"ok": False, "error": "메모만으로 쓸 내용이 없습니다. 메모나 참석자를 적은 뒤 다시 눌러 주세요."}
        return self._write(
            bundle_path, meeting_meta, session_dir, should_cancel,
            report=f"AI가 {source}로 초안을 작성했습니다. 결정 내용과 담당자를 확인하세요.", ask=True,
            share_brief=self.response_share_brief,
            kept="입력한 메모와 참석자" if memo_only_reason else "녹취",
            memo=memo, participants=participants, reference=reference, memo_only_reason=memo_only_reason,
            attachments=attachments, note=note, company=company)

    def revise(self, bundle_path, meeting_meta, session_dir, *, request, base_version, memo, participants,
               reference="", memo_only_reason=None, should_cancel=None, attachments="", note="", company=None):
        """`request` is the user's own words, not the file-tool message `build_revise_message` makes."""
        if not request.strip():
            return {"ok": False, "error": "수정 요청이 비어 있습니다. 고칠 내용을 적어 주세요."}
        return self._write(
            bundle_path, meeting_meta, session_dir, should_cancel, base_version=base_version, task=_REVISE, ask=True,
            extra=(("수정 요청", request), ("확인 답변", _answered(meeting_meta)),
                   ("이전 수정 요청", _requested(meeting_meta))),
            report="AI가 요청대로 새 판본을 작성했습니다. 바뀐 내용을 확인하세요.",
            memo=memo, participants=participants, reference=reference, memo_only_reason=memo_only_reason,
            attachments=attachments, note=note, company=company)

    def resume(self, bundle_path, meeting_meta, session_dir, *, answers, base_version, memo, participants,
               reference="", memo_only_reason=None, should_cancel=None, attachments="", note="", company=None):
        """Write again with the user's answers, which arrive in `meeting_meta["confirmed_answers"]`.

        `base_version` is None when the question was asked before any version existed.
        """
        remark = "\n".join(str(a.get("answer") or "") for a in answers if a.get("id") == "note")
        return self._write(
            bundle_path, meeting_meta, session_dir, should_cancel, base_version=base_version, task=_ANSWER,
            extra=(("확인 답변", _answered(meeting_meta)), ("추가 설명", remark),
                   ("이전 수정 요청", _requested(meeting_meta))),
            report="AI가 답변을 반영해 새 판본을 작성했습니다.", keeps_content=True,
            memo=memo, participants=participants, reference=reference, memo_only_reason=memo_only_reason,
            attachments=attachments, note=note, company=company)

    def review(self, bundle_path, meeting_meta, session_dir, *, base_version, memo, participants,
               reference="", memo_only_reason=None, should_cancel=None, attachments="", note="", company=None):
        result = self._write(
            bundle_path, meeting_meta, session_dir, should_cancel, base_version=base_version, task=_REVIEW,
            checklist=True, keeps_content=True, ask=True,
            share_brief=self.response_share_brief,
            extra=(("확인 답변", _answered(meeting_meta)), ("이전 수정 요청", _requested(meeting_meta))),
            report="AI가 원문과 대조해 검토한 판본을 작성했습니다.",
            memo=memo, participants=participants, reference=reference, memo_only_reason=memo_only_reason,
            attachments=attachments, note=note, company=company)
        return {**result, "review_model": getattr(self.complete, "used_model", "") or None}

    def _write(self, bundle_path, meeting_meta, session_dir, should_cancel, *, memo, participants, reference,
               memo_only_reason, report, kept="기존 회의록", base_version=None, task="", extra=(),
               checklist=False, keeps_content=False, attachments="", note="", company=None, ask=False,
               share_brief=False):
        stop = should_cancel or (lambda: False)
        cancelled = {"ok": False, "aborted": True, "cancelled": True, "error": "사용자 취소"}
        session_dir = Path(session_dir)
        minutes_dir = session_dir / "minutes"
        previous = None
        try:
            if stop():
                return cancelled
            if base_version is not None:
                if not self.sends_sourced_base and version_reference_sources(minutes_dir, int(base_version)):
                    return {"ok": False, "error": "기준 판본을 만들 때 사내 자료를 연결했습니다. "
                            "자료 없이 다시 쓰거나, 자료 전송을 확인한 뒤 이 판본을 사용하세요."}
                base = minutes_dir / f"v{int(base_version)}" / "minutes.md"
                if not base.is_file():
                    return {"ok": False,
                            "error": "기준 회의록을 읽을 수 없습니다. 현재 판본을 확인한 뒤 다시 눌러 주세요."}
                previous = read_session_text(base, encoding="utf-8")
                extra = (("기존 회의록", previous), *extra)
            from realminute.recording.inputs import authoring_transcript, parse_participants_from_minutes, roster_signature, saved_roster

            transcript = "" if memo_only_reason else authoring_transcript(Path(bundle_path))
            external = bool(company and company.external)
            if company:
                extra = (*extra, ("사업", company.project))
                if base_version is not None:
                    old = minutes_dir / f"v{int(base_version)}" / f"v{int(base_version)}-e.md"
                    if old.is_file():
                        external = True
                        extra = (*extra, ("기존 외부제출형", read_session_text(old, encoding="utf-8")))
            source = meeting_meta.get("meeting_time_source")
            clock = meeting_meta.get("meeting_time") or ""
            if source == "recording":
                clock = meeting_meta.get("recording_estimate") or ""
                extra = (*extra, ("녹음 추정 시간", clock))
            planned = meeting_meta.get("participants_status") == PARTICIPANTS_PLANNED
            if planned:
                extra = (*extra, ("예정 참석자", participants))
                participants = ""
            system, material = desktop_authoring.build_prompt(
                meeting_meta.get("title") or "회의", meeting_meta.get("meeting_date") or "",
                transcript, memo, host_org_clause(), reference=reference, participants=participants,
                agenda=meeting_meta.get("agenda") or "", venue=meeting_meta.get("venue") or "",
                meeting_time="" if source == "recording" else clock,
                meeting_purpose=meeting_meta.get("meeting_purpose") or "auto",
                memo_only_reason=memo_only_reason, extra=(*extra, ("첨부 자료", attachments)),
                **({"tools_rule": desktop_authoring.SOURCE_TOOLS_ONLY} if company and company.searches else {}))
            if source == "user" and not clock:
                system += "\n사용자가 비운 회의 시간은 채우지 않습니다."
            if task:
                system += f"\n{task}"
            elif meeting_meta.get("title_source") != "explicit":
                system += "\n첫 줄의 `# ` 제목에는 '회의'만 쓰지 말고 내용에 근거한 회의 주제를 적습니다."
            if checklist:
                system += "\n\n" + (desktop_authoring.GUIDE_DIR / desktop_authoring.REVIEW_CHECKLIST).read_text(encoding="utf-8")
            if external:
                system += f"\n{_EXTERNAL}"
            if ask:
                system += f"\n{_ASK}"
            if share_brief:
                system += f"\n{_SHARE_BRIEF}"
            if stop():
                return cancelled
            answer = self.complete(system, material, stop)
            outside, asked, brief = "", None, ""
            if company or ask:
                answer, outside, asked, brief = _sectioned(answer, share_brief=share_brief)
            if company:
                note = " ".join(part for part in (note, getattr(self.complete, "note", "")) if part)
            minutes = desktop_authoring.clean_minutes(answer)
            outside = desktop_authoring.plain_markdown(outside)
            if external and not outside:
                note = f"{note} 외부제출형은 만들지 못했습니다. 다시 작성해 주세요.".strip()
            questions = None if asked is None or not ask else asked
            if stop():
                return cancelled
            if previous is None or checklist:
                minutes = _restore_summary(minutes, transcript, previous=previous or "",
                                           auto_title=meeting_meta.get("title_source") != "explicit")
            if previous is not None and _damaged(minutes, previous, keeps_content=keeps_content):
                raise desktop_authoring.AuthoringError("bad_output")
            title, explicit = meeting_meta.get("title") or "", meeting_meta.get("title_source") == "explicit"
            if previous is not None and _heading(minutes) == _heading(previous):
                title, explicit = _heading(previous), True
            evidence = f"{transcript}\n{memo}"
            role_entries = roster_evidence(evidence)
            prior = saved_roster(session_dir, previous, base_version) if previous else None
            known = "\n".join(item["raw"] for item in prior or [])
            if previous is None or checklist:
                header = {"meeting_time": clock, "meeting_date": meeting_meta.get("meeting_date") if source else "",
                          "participants_text": participants}

                attending = {entry.split()[0] for entry in roster_evidence(evidence, attending_only=True)}

                def supported(name):
                    if self.team_document and not transcript and not planned and name and name.split()[0] not in memo:
                        return True
                    return _attended(name, evidence, attending)

                check_people = supported if transcript or planned or memo else None
                clear_time = source == "user" and not clock
                minutes = apply_info_header(minutes, header, authoring=True, supported=check_people, clear_time=clear_time,
                                            role_entries=role_entries)
                if outside:
                    header.pop("participants_text")
                    outside = apply_info_header(outside, header, supported=None if participants else check_people,
                                                clear_time=clear_time, role_entries=role_entries)
            if not validate_minutes_text(minutes, title, not explicit)[0]:
                raise desktop_authoring.AuthoringError("bad_output")
            require_session_folders(minutes_dir / "index.json", create=True)
            version = next_minutes_version(minutes_dir)
            while True:
                # A user's edit takes its number the same way, so neither writes over the other.
                try:
                    (minutes_dir / f"v{version}").mkdir()
                    break
                except FileExistsError:
                    version += 1
            write_session_text(minutes_dir / f"v{version}" / "minutes.md", minutes)
            if external and outside:
                write_session_text(minutes_dir / f"v{version}" / f"v{version}-e.md", f"{outside}\n")
            if questions is not None:
                write_session_text(session_dir / PENDING_QUESTIONS_FILENAME,
                                   json.dumps({"questions": questions}, ensure_ascii=False))
        except InterruptedError:
            return cancelled
        except desktop_authoring.AuthoringError as exc:
            codex = company and getattr(self.complete, "tool", "") == "codex"
            quota = {"quota": True} if codex and exc.kind == "cli_quota" else {}
            return {"ok": False, "error": exc.message_keeping(kept), **quota}
        except Exception as exc:
            log.warning("text authoring failed: error_type=%s", type(exc).__name__)
            return {"ok": False, "error": f"{type(exc).__name__}: {public_error(exc)}"}
        # Only this run's file: a cancelled run's version stays on disk and must not be picked up.
        outputs = [item for item in collect_minutes_outputs(session_dir) if item["version"] == version]
        for item in outputs:
            if item["name"] == "minutes.md" and item["sha256"] == sha256_text(minutes):
                item.update(roster_signature(parse_participants_from_minutes(
                    minutes, confirmed=f"{participants}\n{known}", role_entries=role_entries)))
        return {"ok": True, "report_text": f"{report} {note}".strip(), "output_files": outputs,
                "questions": questions or [],
                "opencode_session": None,
                **({"response_share_brief": ResponseShareBrief(version, sha256_text(minutes), brief)} if brief else {})}
