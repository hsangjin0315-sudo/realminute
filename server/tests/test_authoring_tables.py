from __future__ import annotations

import copy
import re
import unittest
from collections import deque
from itertools import product

DECISIONS = """
| L1 | 빈 값 | 0개 | * | none |
| L2 | 빈 값 | 1개 이상 | 켜짐 | 관리자 기본값 |
| L3 | 빈 값 | 1개 이상 | 꺼짐 | 못 찾음 |
| L4 | none | * | * | none |
| L5 | 그 밖의 id | 1개 이상 | 켜짐 | 그 선택지 |
| L6 | 그 밖의 id | * | 꺼짐 | 못 찾음 |
| A1 | 누름 없음 | * | * | * | * | * | 안 함 | 0 | 0 |
| A1-1 | 만들기·중지·다시 전사 | 편집 미만 | * | * | * | * | 안 함 | 0 | 0 |
| A2 | 만들기·중지 | 편집 이상·게스트의 중지 | 못 찾음 | * | * | * | 안 함 | 0 | 0 |
| A2-1 | 만들기·중지·다시 전사 | 편집 이상·게스트의 중지 | * | 외부 꺼짐 | * | * | 안 함 | 0 | 0 |
| A3 | 만들기·중지·다시 전사 | 편집 이상·게스트의 중지 | * | * | 다름 | * | 안 함 | 0 | 0 |
| A4 | 만들기·중지 | 편집 이상·게스트의 중지 | 켜짐 | * | 같음 | 외부 AI | 시작 | 보인 곳에만 | 엔진대로 |
| A5 | 만들기·중지 | 편집 이상·게스트의 중지 | 켜짐 | * | 같음 | 로컬 AI | 시작 | 0 | 엔진대로 |
| A6-1 | 만들기 | 편집 이상 | 켜짐 | 필요 없음 | 같음 | AI 없음 | 안 함 | 0 | 0 |
| A6 | 만들기·중지 | 편집 이상·게스트의 중지 | 켜짐 | * | 같음 | AI 없음 | 녹취만 | 0 | 엔진대로 |
| A7 | 다시 전사 | 편집 이상 | * | * | 같음 | * | 녹취만 | 0 | 엔진대로 |
| R1 | * | * | 로컬 | * | * | 0 |
| R2 | 누름 아님 | * | 외부 | * | * | 0 |
| R3 | 누름 | 그 밖 | 외부 | * | * | 0 |
| R4 | 누름 | 편집 이상·게스트 | 외부 | 꺼짐 | * | 0 |
| R5 | 누름 | 편집 이상·게스트 | 외부 | 켜짐 | 다름 | 0 |
| R6 | 누름 | 편집 이상·게스트 | 외부 | 켜짐 | 같음 | 보인 곳에만 |
| S1 | 그 밖 | * | * | * | * | * | * | * | 안 함 | 0 |
| S2 | 누름 | 일부만 | * | * | * | * | * | * | 안 함 | 0 |
| S3 | 누름 | 본 회의 | 그 밖 | * | * | * | * | * | 안 함 | 0 |
| S4 | 누름 | 본 회의 | 편집 이상·게스트 | 끊김 | * | * | * | * | 안 함 | 0 |
| S5 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 안 됨 | * | * | * | 안 함 | 0 |
| S5-1 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 됨 | 다름 | * | * | 안 함 | 0 |
| S6 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 됨 | 같음 | 없음 | AI | 시작 | 0 |
| S6-1 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 됨 | 같음 | 없음 | AI 없음 | 녹취만 | 0 |
| S7 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 됨 | 같음 | 있음 | AI | 시작 | 보인 곳에만 |
| S7-1 | 누름 | 본 회의 | 편집 이상·게스트 | 바로 | 됨 | 같음 | 있음 | AI 없음 | 녹취만 | 보인 곳에만 |
| B0 | 끝남 | * | * | * | * | 0 |
| B1 | 살아 있음 | 외부 AI | 끔 | * | * | 0 |
| B2 | 살아 있음 | 외부 AI | 허용 | 기다림 | * | 0 |
| B2-1 | 살아 있음 | 외부 AI | 허용 | 안 함 | * | 0 |
| B3 | 살아 있음 | 외부 AI | 허용 | 있음 | 안 | 발췌만 |
| B3-1 | 살아 있음 | 외부 AI | 허용 | 있음 | 넘음 | 제목만 |
| B4 | 살아 있음 | 로컬 AI | 끔 | * | * | 0 |
| B5 | 살아 있음 | 로컬 AI | 허용 | * | * | 0 |
| B6 | 살아 있음 | AI 없음 | * | * | * | 0 |
| C1 | 없음 | * | * | * | 0 |
| C2 | 있음 | 끔 | * | * | 0 |
| C2-1 | 있음 | 승인 받음·승인 없이 | 끝남 | * | 0 |
| C3 | 있음 | 승인 받음 | 살아 있음 | 함 | 1회 |
| C3-1 | 있음 | 승인 받음 | 살아 있음 | 안 함 | 0 |
| C4 | 있음 | 승인 없이 | 살아 있음 | * | 1회 |
"""

TRANSITIONS = """
| 작업 없음 | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
| `queued` | cancelled | failed | unclear_retry_needed | failed | 그대로 | 그대로 | cancelled | 그대로 | 그대로 |
| `running` (전사) | cancelled | failed | unclear_retry_needed | failed | 그대로 | 그대로 | cancelled | 그대로 | 그대로 |
| 발췌 확인 대기 | cancelled | failed | unclear_retry_needed | failed | 그대로 | 그대로 | cancelled | 그대로 | 그대로 |
| `authoring` | cancelled | failed | unclear_retry_needed | failed | failed | 그대로 | cancelled | cancelled | 그대로 |
| 검색 승인 대기 | cancelled | failed | unclear_retry_needed | failed | failed | 그대로 | cancelled | cancelled | 그대로 |
| `awaiting_answer` | cancelled | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | cancelled | 그대로 |
| `transcript_low` (보류) | cancelled | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
| `review_pending` | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
| `failed`·`validation_failed`·`unclear_retry_needed` | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
| `transcript_completed` (녹취만 끝남) | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
| `cancelled` | 그대로 | 그대로 | 그대로 | 그대로 | 그대로 | queued | 그대로 | 그대로 | 그대로 |
"""

AXES = {
 "L": [("빈 값","none","그 밖의 id"),("0개","1개 이상"),("켜짐","꺼짐")],
 "A": [("만들기","중지","다시 전사","누름 없음"),("편집 이상","게스트의 중지","편집 미만"),("켜짐","못 찾음"),("로컬","외부","외부 꺼짐","필요 없음"),("같음","다름"),("외부 AI","로컬 AI","AI 없음")],
 "R": [("누름","누름 아님"),("편집 이상","게스트","그 밖"),("외부","로컬"),("켜짐","꺼짐"),("같음","다름")],
 "S": [("누름","그 밖"),("본 회의","일부만"),("편집 이상","게스트","그 밖"),("바로","끊김"),("됨","안 됨"),("같음","다름"),("없음","있음"),("AI","AI 없음")],
 "B": [("살아 있음","끝남"),("외부 AI","로컬 AI","AI 없음"),("허용","끔"),("있음","기다림","안 함"),("안","넘음")],
 "C": [("있음","없음"),("끔","승인 받음","승인 없이"),("살아 있음","끝남"),("함","안 함")],
}
NOUT = {"L":1,"A":3,"R":1,"S":2,"B":1,"C":1}
def word(cell): return cell.replace("`","").split(".")[0].split(",")[0].strip()
def read():
    T = {}
    for k, ax in AXES.items():
        rows = []
        for m in re.finditer(rf"^\| ({k}\d(?:-\d)?) \|(.*)\|$", DECISIONS, re.M):
            c = [x.strip() for x in m[2].split("|")]; cond = []
            for cell, vals in zip(c, ax):
                got = set(vals) if cell == "*" else set(cell.split("·"))
                assert got <= set(vals), (m[1], cell, "입력 값에 없는 말"); cond.append(got)
            rows.append([m[1], cond, [word(x) for x in c[len(ax):len(ax)+NOUT[k]]]])
        T[k] = rows
    return T
def look(T, k, c):
    for name, cond, out in T[k]:
        if all(v in s for v, s in zip(c, cond)): return name, out
    return None, None

def want_L(v, ai, target):
    if v == "none" or v == "빈 값" and ai == "0개": return "none"
    if ai == "0개" or target == "꺼짐": return "못 찾음"
    return "관리자 기본값" if v == "빈 값" else "그 선택지"
def want_A(path, right, choice, stt, shown, kind):
    go = path != "누름 없음" and right != "편집 미만" and stt != "외부 꺼짐" and shown == "같음"
    if path == "다시 전사": return ["녹취만" if go else "안 함", "0", "엔진대로" if go else "0"]
    go = go and choice == "켜짐"
    if kind == "AI 없음":
        go = go and (stt != "필요 없음" or path == "중지")
        return ["녹취만" if go else "안 함", "0", "엔진대로" if go else "0"]
    return ["시작" if go else "안 함", "보인 곳에만" if go and kind == "외부 AI" else "0", "엔진대로" if go else "0"]
def want_R(start, who, eng, link, shown):
    return ["보인 곳에만" if start == "누름" and who != "그 밖" and (eng, link, shown) == ("외부","켜짐","같음") else "0"]
def want_S(how, scope, who, sent, ready, shown, dest, pick):
    go = (how, scope, sent, ready, shown) == ("누름","본 회의","바로","됨","같음") and who != "그 밖"
    return [("녹취만" if pick == "AI 없음" else "시작") if go else "안 함", "보인 곳에만" if go and dest == "있음" else "0"]
def want_B(run, kind, admin, ok, cap):
    if (run, kind, admin, ok) != ("살아 있음","외부 AI","허용","있음"): return ["0"]
    return ["발췌만" if cap == "안" else "제목만"]
def want_C(sup, mode, run, yes):
    return ["1회" if sup == "있음" and run == "살아 있음" and (mode == "승인 없이" or mode == "승인 받음" and yes == "함") else "0"]

def tables(T):
    n, used, bad = 0, set(), []
    W = {"L": lambda *c: [want_L(*c)], "A": want_A, "R": want_R, "S": want_S, "B": want_B, "C": want_C}
    for k, ax in AXES.items():
        for c in product(*ax):
            if k == "L" and c[0] != "none" and c[1:] == ("0개","켜짐") : continue
            if k == "A" and c[1] == "게스트의 중지" and c[0] in ("만들기","다시 전사"): continue
            n += 1; name, out = look(T, k, c); used.add(name)
            if out != W[k](*c): bad.append((k, name, c, out))
    return n, used, bad

AUTHOR = {"팀": ("외부 AI", {"가","나"}), "팀(보내는 곳 바뀜)": ("외부 AI", {"가","다"}), "다른 외부": ("외부 AI", {"다"}), "로컬": ("로컬 AI", set()), "없이": ("AI 없음", set())}
STT = {"로컬": ("로컬", set()), "외부": ("외부", {"음성1"}), "다른 외부": ("외부", {"음성2"}), "외부 꺼짐": ("외부 꺼짐", {"음성1"}), "필요 없음": ("필요 없음", set())}
WEB = {"끔": set(), "승인 받음": {"검색1"}, "승인 없이": {"검색1"}, "승인 없이(제공자 바뀜)": {"검색2"}}
def leaks(T, compare="all"):
    n, bad = 0, []
    for a0, s0, w0, a1, s1, w1 in product(AUTHOR, STT, WEB, AUTHOR, STT, WEB):
        if (s0 == "필요 없음") != (s1 == "필요 없음"): continue
        n += 1; web = lambda a, w: WEB[w] if AUTHOR[a][0] == "외부 AI" else set()
        shown = AUTHOR[a0][1] | STT[s0][1] | web(a0, w0)
        cid = lambda a: a.split("(")[0]; mode = lambda a, w: w.split("(")[0] if web(a, w) else ""
        same = (compare == "guest" or cid(a0) == cid(a1)) and (compare == "id" or AUTHOR[a0][1] | STT[s0][1] == AUTHOR[a1][1] | STT[s1][1]
               and (compare == "no-web" or (web(a0, w0), mode(a0, w0)) == (web(a1, w1), mode(a1, w1))))
        _, (go, text, voice) = look(T, "A", ("만들기","편집 이상","켜짐",STT[s1][0],"같음" if same else "다름",AUTHOR[a1][0]))
        went = (AUTHOR[a1][1] if text == "보인 곳에만" else set()) | (STT[s1][1] if voice == "엔진대로" else set())
        if go == "시작" and web(a1, w1):
            asks = [look(T, "C", ("있음", w1.split("(")[0], "살아 있음", yes))[1][0] for yes in ("함","안 함")]
            if "1회" in asks: went |= web(a1, w1)
            if asks[1] == "1회" and w0.split("(")[0] != "승인 없이": bad.append(("승인 없이 보냄이 안 보였음", a0, w0, "→", w1))
        if not went <= shown: bad.append((a0, s0, w0, "→", a1, s1, w1, went - shown))
        if go == "안 함" and same and s1 != "외부 꺼짐" and (a1, s1) != ("없이", "필요 없음"): bad.append(("막지 않아야 함", a0, s0))
    return n, bad

EVENTS = ["취소","실패","재시작","설정","입력","또 누름","권한","이동","열람자"]
def read_states():
    M = {}
    for line in TRANSITIONS.strip().split("\n"):
        c = [x.strip() for x in line.strip("|").split("|")]
        assert len(c) == 10 and all(c), c
        for s in c[0].split("·"): M[s.split(" (")[0].strip("`")] = dict(zip(EVENTS, c[1:]))
    return M
BUSY = {"queued","running","발췌 확인 대기","authoring","검색 승인 대기","awaiting_answer"}
SENDS = BUSY - {"awaiting_answer"}
PICKED = {"authoring","검색 승인 대기","awaiting_answer"}
BEFORE = BUSY - PICKED
def none_way(T):
    return ["transcript_completed"] if look(T, "A", ("만들기","편집 이상","켜짐","로컬","같음","AI 없음"))[1][0] == "녹취만" else ["발췌 확인 대기","authoring"]
def run(M, recheck=True, hide=True, none=("transcript_completed",)):
    first = ("작업 없음",) + (True,)*7; prev = {first: None}; q = deque([first])
    def path(s, last):
        out = [last]
        while prev[s]: s, e = prev[s]; out.append(e)
        return " → ".join(out[::-1])
    while q:
        s = q.popleft(); st, right, conf, inp, still, seen, press, ai = s; nxt = []
        for e in EVENTS:
            to = M[st][e]; to = st if to == "그대로" else to
            r, c, i, m, v, p = right, conf, inp, still, seen, press
            if e == "권한": r = False
            if e == "설정" and st in BUSY: c = False
            if e == "입력" and st in {"authoring","검색 승인 대기"}: i = False
            if e == "이동" and st in PICKED: m = False
            if e == "열람자" and st in PICKED: v = False
            if e == "재시작" and st in SENDS: p = False
            if e == "또 누름" and st not in BUSY and right and to != st: r = c = i = m = v = p = True
            if e == "또 누름" and st not in BUSY and not right: to = st
            if e == "실패" and st in SENDS and to != "failed": return len(prev), "실패한 작업이 이어지거나 멈춤", path(s, e)
            if e == "이동" and st in BEFORE and to != st: return len(prev), "9 작성 AI를 부르기 전인데 옮겼다고 취소됨", path(s, e)
            for a in ((True, False) if e == "또 누름" and st not in BUSY and to != st else (ai,)): nxt.append((e, (to, r, c, i, m, v, p, a)))
        go = {"queued": ["running"], "running": ["발췌 확인 대기","authoring","transcript_low"], "발췌 확인 대기": ["authoring"], "authoring": ["검색 승인 대기","awaiting_answer","validation_failed"], "검색 승인 대기": ["authoring"]}
        if st == "running" and not ai: go["running"] = list(none)
        for to in go.get(st, []): nxt.append((f"진행:{to}", (to,) + s[1:]))
        if st == "awaiting_answer":
            if not seen and not hide: return len(prev), "8 참고 회의를 못 보는 사람에게 AI 질문이 보임", path(s, "질문 보기")
            nxt.append(("편집자가 답함", ("authoring", True, True, True, still, seen, True, ai)) if seen or not recheck else ("답변 전 확인에서 취소", ("cancelled",) + s[1:]))
        if st == "authoring":
            if seen or not recheck: nxt.append(("저장", ("review_pending",) + s[1:]))
            else: nxt.append(("저장 직전 폐기", ("failed",) + s[1:]))
        for e, t in nxt:
            to = t[0]
            if not t[7] and (to in PICKED or to == "발췌 확인 대기" or e == "저장"): return len(prev), "10 「AI 없음」인데 작성으로 감", path(s, e)
            if to in SENDS:
                for ok, why in zip(t[1:7], ("2 권한 없는 사람의 작업이 계속 보냄","2 바뀐 설정으로 계속 보냄","5 옛 입력으로 계속 작성","5 옮긴 뒤 옛 실행이 계속됨", None, "3 재시작 뒤 저절로 이어감")):
                    if not ok and why: return len(prev), why, path(s, e)
            if e == "저장" and not all(t[1:7]): return len(prev), "7 참고 회의를 못 보는 사람이 있는 판본" if all(t[1:5]) and t[6] else "5 버려야 할 결과를 저장", path(s, e)
            if st == "cancelled" and e == "저장": return len(prev), "5", path(s, e)
            if e == "또 누름" and st not in BUSY and right and to != "queued": return len(prev), "다시 눌러도 시작 안 함", path(s, e)
            if e == "취소" and st in BUSY | {"transcript_low"} and to != "cancelled": return len(prev), "취소가 안 먹음", path(s, e)
            if e == "또 누름" and st in BUSY and to != st: return len(prev), "4 진행 중 작업이 둘", path(s, e)
            if t not in prev: prev[t] = (s, e); q.append(t)
    return len(prev), "", ""


class DecisionTables(unittest.TestCase):
    def test_every_combination_has_the_decided_answer(self):
        T = read()
        _, used, bad = tables(T)
        self.assertEqual(bad, [])
        self.assertEqual(used, {row[0] for k in T for row in T[k]})

    def test_deleting_any_row_is_noticed(self):
        T = read()
        for k in T:
            for row in T[k]:
                cut = copy.deepcopy(T)
                cut[k] = [r for r in cut[k] if r[0] != row[0]]
                self.assertTrue(tables(cut)[2], row[0])

    def test_nothing_goes_where_the_button_did_not_show(self):
        T = read()
        for compare in ("all", "guest"):
            self.assertEqual(leaks(T, compare)[1], [], compare)
        for weaker in ("id", "no-web"):
            self.assertTrue(leaks(T, weaker)[1], weaker)


class TransitionTable(unittest.TestCase):
    def test_invariants_hold_in_every_reachable_state(self):
        _, why, path = run(read_states(), none=none_way(read()))
        self.assertEqual(why, "", path)

    def test_leaving_any_changed_cell_unchanged_is_noticed(self):
        M = read_states()
        for state, event in product(M, EVENTS):
            if M[state][event] == "그대로":
                continue
            weaker = copy.deepcopy(M)
            weaker[state][event] = "그대로"
            self.assertTrue(run(weaker)[1], (state, event))

    def test_hiding_and_rechecking_are_load_bearing(self):
        for off in ({"hide": False}, {"recheck": False}):
            self.assertTrue(run(read_states(), **off)[1], off)


if __name__ == "__main__":
    unittest.main()
