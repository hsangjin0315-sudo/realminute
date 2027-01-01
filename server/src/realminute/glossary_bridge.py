"""단어집 중간다리: 전사에 적힌 해외 인명·기관명 표기를 단어집의 영문 표준어와 발음으로 대조한다.

전사 모델은 한국어 문장 안의 해외 이름을 한글로 음차하고("Somchai" → "솜차이"), 영어 문장 안에서도
철자를 틀린다("Bounthavy" → "Buntavi"). 단어집의 해외 인명은 메일 연락처에서 온 영문 표기다.
두 표기를 이어 주는 것이 이 모듈이다. 한글 낱말은 로마자로 바꾸고, 양쪽을 같은 소리 묶음
(b/p/v, d/t, g/k/kh, j/ch/ts/z, x/s, th→t, ph→p, 모음 일부)으로 접은 뼈대끼리 비교한다.

범위: 영문 표기를 가진 인물·기관 항목만 대조한다. 한글끼리(정민재/정민제)와 지명·약어는 하지
않는다(지명은 단어집에 없고, 짧은 낱말은 오탐이 많다). 대조 결과는 후보이며, 작성 모델이 검색으로
확인한 뒤 쓴다. 씨앗 별칭을 힌트로 내보내지 않는 원칙(검색 동의어 문제)과는 별개다 — 여기서
나가는 것은 이 회의 전사에 실제로 나온 표기와 그에 대응하는 표준어뿐이다.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Iterable

_CHO = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h"]
_JUNG = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae", "oe", "yo", "u", "wo", "we", "wi",
         "yu", "eu", "ui", "i"]
_JONG = ["", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "l", "l", "l", "p", "l", "m", "p", "p", "t", "t",
         "ng", "t", "t", "k", "t", "p", "t"]

# 이름 뒤에 붙는 호칭·직함·조사. 떼어 낸 형태와 원형을 모두 후보로 본다("솜차이"의 "이"를
# 조사로 오인해도 원형이 남는다).
_SUFFIXES = sorted([
    "국장님", "담당관님", "박사님", "실장님", "대표님", "선생님", "과장님", "팀장님", "부장님", "이사님", "매니저님",
    "코디네이터", "담당관", "조정관", "국장", "박사", "실장", "대표", "과장", "팀장", "부장", "이사", "매니저",
    "씨한테", "씨에게", "씨가", "씨는", "씨를", "씨의", "씨도", "씨",
    "님", "께서", "에게", "한테", "에서", "이랑", "랑", "하고", "은", "는", "이", "가", "을", "를", "의", "와", "과", "도",
], key=len, reverse=True)

# 이름 자리 표지: 한글 후보 바로 뒤(붙어 있거나 다음 낱말)에 이것이 오면 이름으로 본다.
_TITLES = ("씨", "님", "국장", "담당관", "박사", "실장", "대표", "과장", "팀장", "부장", "이사", "매니저", "코디네이터",
           "조정관", "장관", "차관", "교수", "위원장", "회장", "사장", "선생", "대사", "차장", "주임", "사무관", "소장",
           "원장", "청장", "시장", "전문가", "연구원", "담당자", "고문", "총장", "의원")

_KOREAN_SURNAMES = {
    "kim", "lee", "yi", "rhee", "park", "pak", "bak", "jung", "jeong", "chung", "han", "choi", "choe", "jang", "chang",
    "kang", "cho", "jo", "yoon", "yun", "lim", "im", "shin", "sin", "oh", "seo", "suh", "kwon", "hwang", "ahn", "an",
    "song", "hong", "yu", "yoo", "ryu", "ko", "go", "moon", "mun", "yang", "son", "sohn", "bae", "baek", "paik", "heo",
    "hur", "nam", "shim", "sim", "noh", "roh", "ha", "kwak", "sung", "seong", "cha", "joo", "ju", "woo", "koo", "ku",
    "min", "na", "ra", "jin", "ji", "eom", "um", "byun", "byeon", "chae", "won", "bang", "cheon", "chun", "gong", "kong",
    "hyun", "ham", "yeo", "choo", "chu", "do", "seok", "suk", "sun", "seol", "ma", "gil", "wi", "pyo", "myung", "ki",
    "yuk", "yeom", "yeon", "namgung", "ban", "geum", "ok", "mo", "tak",
}

# 영어 문장 첫머리·직함·달 이름 등 이름이 아닌 대문자 낱말.
_LATIN_STOP = {
    "yes", "no", "thank", "thanks", "good", "great", "okay", "ok", "hello", "hi", "dear", "best", "regards", "please",
    "director", "doctor", "dr", "mr", "ms", "mrs", "sir", "madam", "officer", "coordinator", "manager", "team",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "the", "this", "that", "we", "you", "they", "he", "she", "it", "also", "but", "and", "so", "see", "can", "could",
    "lao", "korea", "korean", "english", "station", "water", "level", "district", "province", "city", "ministry",
}

_PREDICATE_ENDINGS = ("니다", "세요", "어요", "아요", "해요", "하죠", "되죠", "했죠", "하고", "하면", "해서", "했고",
                      "하는", "되는", "있는", "없는", "는데", "거든", "겠습", "드릴", "할게", "할까", "인데",
                      "까요", "나요", "가요", "네요", "데요", "군요", "죠")
_PARTICLE_ENDINGS = ("에서", "에게", "한테", "으로", "에는", "에도", "까지", "부터", "처럼", "보다", "에서는")

_NAME_STOP = {
    "member", "executive", "trainee", "director", "directora", "operaciones", "gerencia", "manager", "officer",
    "assistant", "asst", "partners", "partner", "group", "events", "bags", "ribbon", "blue", "cement", "team",
    "office", "coordinator", "consultant", "consulting", "company", "corporation", "limited", "ltd", "llc", "inc",
    "de", "del", "la", "los", "las", "van", "von", "der", "bin", "binti",
}

MIN_SKELETON = 5
MIN_CONSONANTS = 2
THRESHOLD = 0.86
PAIR_THRESHOLD = 0.9  # 이웃 두 낱말을 붙인 후보는 더 엄격하게
LENGTH_RATIO = 0.7    # 뼈대 길이가 이만큼도 안 닮으면 비교하지 않는다
NOTE_LIMIT = 80       # 지시문에 붙이는 항목 메모(소속·직함) 길이 상한

# 사용자가 직접 확인한 항목: 사용자 단어장·수동 등록, 그리고 확인 질문 답변·사람 수정본에서 확정된 학습.
# 자동 수집(seed)과 모델 검토 학습은 여기에 들지 않는다 — 대조는 발음만 보므로 발음이 닮은 다른 사람을
# 후보로 낼 수 있고(2026-10-01 리허설: 새 인물 '빌라이반' → 기존 인물 Vilayphone Inthavong), 작성이 검색으로
# 소속·사업 맥락을 확인해 가려 쓰게 한다(그 실행에서 작성은 이름을 쓰지 않고 철자 확인으로 남겼다).
# 답변으로만 알려진 사람은 위키에 없어 검색 확인이 늘 실패하므로, 이 구분 없이는 같은 질문이 되풀이된다.
_USER_SOURCES = ("user", "manual")
_USER_LEARNED_ORIGINS = ("answer", "user_edit")


def confirmed_by_user(entry) -> bool:
    """사용자가 직접 확인한 확정 항목인가."""
    if str(getattr(entry, "status", "") or "") != "confirmed":
        return False
    source = str(getattr(entry, "source", "") or "")
    if source in _USER_SOURCES:
        return True
    evidence = getattr(entry, "evidence", None)
    origin = str(evidence.get("origin") or "") if isinstance(evidence, dict) else ""
    return source == "learned" and origin in _USER_LEARNED_ORIGINS


def entry_note(entry, limit: int = NOTE_LIMIT) -> str:
    """항목 메모(답변에 나온 소속·직함 등) 한 줄. 자동 수집 항목에는 없다."""
    if str(getattr(entry, "source", "") or "") == "seed":
        return ""
    evidence = getattr(entry, "evidence", None)
    note = evidence.get("note") if isinstance(evidence, dict) else ""
    note = " ".join(str(note or "").split())
    return note if len(note) <= limit else note[: limit - 1].rstrip() + "…"


def romanize_hangul(word: str) -> str:
    """한글 음절을 로마자로(개정 로마자 표기의 단순형, 음운 변동은 보지 않는다)."""
    out = []
    for ch in word:
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            out.append(_CHO[code // 588] + _JUNG[(code % 588) // 28] + _JONG[code % 28])
        else:
            out.append(ch)
    return "".join(out)


def skeleton(text: str) -> str:
    """로마자 표기를 같은 소리 묶음으로 접은 뼈대."""
    s = unicodedata.normalize("NFKD", text.lower())
    s = "".join(c for c in s if "a" <= c <= "z")
    s = re.sub(r"c(?!h)", "k", s)
    s = s.replace("sy", "s")
    for a, b in (("tch", "c"), ("dzh", "c"), ("ch", "c"), ("sh", "s"), ("zh", "c"), ("dj", "c"), ("ts", "c"),
                 ("tz", "c"), ("ph", "p"), ("th", "t"), ("kh", "k"), ("gh", "k"), ("ck", "k"), ("qu", "ku")):
        s = s.replace(a, b)
    s = s.translate(str.maketrans({"j": "c", "z": "c", "x": "s", "q": "k", "v": "p", "w": "u", "f": "p", "y": "i",
                                   "l": "r", "b": "p", "d": "t", "g": "k"}))
    for a, b in (("ou", "u"), ("oo", "u"), ("ae", "e"), ("eo", "o"), ("eu", ""), ("ui", "i")):
        s = s.replace(a, b)
    s = s[:1] + s[1:].replace("h", "")
    return re.sub(r"(.)\1+", r"\1", s)


def _consonants(sk: str) -> str:
    return re.sub(r"[aeiou]", "", sk)


def similarity(a: str, b: str) -> float:
    """뼈대 전체와 자음 뼈대의 일치율 평균."""
    return 0.5 * SequenceMatcher(None, a, b).ratio() + 0.5 * SequenceMatcher(None, _consonants(a), _consonants(b)).ratio()


def _beside_english(line: str, start: int, end: int) -> bool:
    before = re.search(r"([A-Za-z]{2,})[\s,.:;!?'\"]*$", line[:start])
    after = re.match(r"^[\s,.:;!?'\"]*([A-Za-z]{2,})", line[end:])
    return any(m and not m.group(1).isupper() for m in (before, after))


def _hangul_candidates(text: str) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    for line_match in re.finditer(r"[^\n]+", text):
        line, base = line_match.group(0), line_match.start()
        words = [(m.start() + base, m.group(0)) for m in re.finditer(r"[가-힣]+", line)]
        forms: list[tuple[int, str, str, bool]] = []  # (위치, 표기, 뒤따르는 낱말, 영어 낱말 옆)
        for i, (pos, w) in enumerate(words):
            nxt = words[i + 1][1] if i + 1 < len(words) else ""
            lo = pos - base
            forms.append((pos, w, nxt, _beside_english(line, lo, lo + len(w))))
            if nxt:
                hi = words[i + 1][0] - base + len(nxt)
                forms.append((pos, w + " " + nxt, words[i + 2][1] if i + 2 < len(words) else "",
                              _beside_english(line, lo, hi)))
        for pos, w, nxt, mixed in forms:
            if any(part.endswith(_PREDICATE_ENDINGS) for part in w.split()):
                continue
            titled_next = nxt.startswith(_TITLES)
            if " " in w and not titled_next:
                continue  # 두 낱말을 붙인 후보는 호칭·직함이 뒤따를 때만("분 탑이 국장님")
            variants = {} if w.endswith(_PARTICLE_ENDINGS) else {w: titled_next}
            for suf in _SUFFIXES:
                if w.endswith(suf) and len(w) - len(suf) >= 2:
                    variants[w[: -len(suf)]] = suf.startswith(_TITLES) or titled_next
            for v, titled in variants.items():
                if not (titled or mixed):
                    continue
                if 2 <= len(v.replace(" ", "")) <= 7:
                    out.append((pos, v, romanize_hangul(v.replace(" ", ""))))
    return out


def _latin_candidates(text: str) -> list[tuple[int, str, str]]:
    out = []
    for m in re.finditer(r"\b[A-Z][A-Za-z'\-]{2,}\b", text):
        w = m.group(0)
        if w.lower() in _LATIN_STOP or (w.isupper() and len(w) <= 6):
            continue
        out.append((m.start(), w, w))
    return out


def _name_keys(entries: Iterable) -> list[tuple[str, object]]:
    """(영문 낱말의 뼈대, 항목). 영문 표기를 가진 인물·기관만, 짧은 낱말은 뺀다."""
    keys = []
    for e in entries:
        if getattr(e, "status", "") == "retired" or getattr(e, "kind", "") not in ("인물", "기관"):
            continue
        names = [getattr(e, "canonical", "")] + list(getattr(e, "aliases", []) or [])
        for name in names:
            if not re.search(r"[A-Za-z]", name or "") or re.search(r"[가-힣]", name or ""):
                continue
            if getattr(e, "kind", "") == "인물" and any(
                t.lower() in _KOREAN_SURNAMES for t in re.split(r"[\s.,()\-]+", name) if t
            ):
                continue
            tokens = re.split(r"[\s.,()\-]+", name)
            tokens += [t.replace("-", "") for t in re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)+", name)]
            for token in tokens:
                if (token.isupper() and len(token) <= 6) or token.lower() in _NAME_STOP:
                    continue
                sk = skeleton(token)
                if len(sk) >= MIN_SKELETON and len(_consonants(sk)) >= MIN_CONSONANTS:
                    keys.append((sk, e))
    return keys


def bridge_matches(text: str, entries: Iterable, limit: int = 20) -> list[dict]:
    """전사 본문에서 단어집 영문 표준어와 발음·철자가 비슷한 표기를 찾는다.

    반환: [{"heard", "canonical", "kind", "score", "confirmed_by_user", "note"}] — 전사에 처음 나온 순서,
    같은 표기는 가장 높은 점수 하나. 전사에 표준어 낱말이 그대로 있으면(이미 맞음) 내보내지 않는다.
    """
    keys = _name_keys(entries)
    if not keys or not text:
        return []
    canonical_tokens = {t.lower() for _k, e in keys for t in re.split(r"[\s.,()\-]+", getattr(e, "canonical", "")) if t}
    found: list[tuple[int, str, float, object]] = []
    for pos, heard, roman in _hangul_candidates(text) + _latin_candidates(text):
        sk = skeleton(roman)
        if len(sk) < MIN_SKELETON or len(_consonants(sk)) < MIN_CONSONANTS:
            continue
        if heard.lower() in canonical_tokens:  # 영문 표기가 이미 표준어와 같다
            continue
        for key, entry in keys:
            if sk[0] != key[0]:
                continue
            if min(len(sk), len(key)) / max(len(sk), len(key)) < LENGTH_RATIO:
                continue
            score = similarity(sk, key)
            if score >= (PAIR_THRESHOLD if " " in heard else THRESHOLD):
                found.append((pos, heard, score, entry))
    # 같은 항목에 겹치는 표기(원형·조사 뗀 형태·이웃 낱말 붙인 형태) 가운데 하나만 남긴다.
    # 붙인 표기는 0.06을 깎고 비교하고, 같으면 긴 쪽(원형)을 남긴다.
    def rank(item):
        _pos, heard, score, _e = item
        return (score - (0.06 if " " in heard else 0.0), len(heard))

    chosen: list[tuple[int, str, float, object]] = []
    for item in sorted(found, key=rank, reverse=True):
        _pos, heard, _score, entry = item
        flat = heard.replace(" ", "")
        if any(c[3] is entry and (flat in c[1].replace(" ", "") or c[1].replace(" ", "") in flat) for c in chosen):
            continue
        if any(c[1] == heard for c in chosen):
            continue
        chosen.append(item)
    out = []
    for pos, heard, score, entry in sorted(chosen, key=lambda c: c[0]):
        out.append({"heard": heard, "canonical": entry.canonical, "kind": entry.kind, "score": round(score, 3),
                    "confirmed_by_user": confirmed_by_user(entry), "note": entry_note(entry)})
        if len(out) >= limit:
            break
    return out
