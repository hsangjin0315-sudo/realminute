import assert from "node:assert/strict";
import { test } from "node:test";
import type { Session } from "../../types.ts";
import type { Directory } from "./attendee-picker.ts";
import { attendeeRecommendations, attendeesStillVisible, loadPrepSessions, titleRecommendations, type SuggestedAttendee } from "./prep-recommendations.ts";

const directory: Directory = {
  organization: "예시기관",
  people: [
    { department: "기획", name: "예시 가람", role: "담당" },
    { department: "지원", name: "예시 나래" },
    { department: "지원", name: "예시 보람" },
  ],
};

function meeting(id: string, title: string, date: string, groups: { org?: string; names?: string[] }[], extra: Partial<Session> = {}): Session {
  return {
    session_id: id, title, meeting_date: date, status: "completed", status_bucket: "done",
    index: { participants: groups }, ...extra,
  };
}

const past = [
  meeting("s1", "주간 점검", "2026-12-20", [{ org: "예시기관", names: ["예시 가람"] }, { org: "협력 기관", names: ["외부 한명"] }]),
  meeting("s2", "주간 점검", "2026-12-10", [{ org: "예시기관", names: ["예시 가람", "예시 나래"] }]),
  meeting("s3", "사업 협의", "2026-12-25", [{ org: "예시기관", names: ["예시 보람"] }, { org: "협력 기관", names: ["외부 한명"] }]),
  meeting("s4", "주간 점검 협의", "2026-12-24", [{ org: "예시기관", names: ["예시 보람", "예시 가람"] }]),
];

test("title suggestions rank by meeting-name relevance, then frequency, then recency", () => {
  assert.deepEqual(titleRecommendations(past, "").map(row => row.title), ["주간 점검", "사업 협의", "주간 점검 협의"]);
  assert.deepEqual(titleRecommendations(past, "협의").map(row => row.title), ["사업 협의", "주간 점검 협의"]);
  assert.equal(titleRecommendations(past, "")[0].count, 2);
  assert.equal(titleRecommendations(past, "")[0].lastDate, "2026-12-20");
  assert.deepEqual(titleRecommendations([
    meeting("a", "최근 회의", "2026-12-28", []),
    meeting("b", "자주 한 회의", "2026-11-01", []),
    meeting("c", "자주 한 회의", "2026-11-02", []),
  ], ""), [{ title: "자주 한 회의", count: 2, lastDate: "2026-11-02" }, { title: "최근 회의", count: 1, lastDate: "2026-12-28" }]);
});

test("title suggestions exclude damaged, planned and in-progress sessions", () => {
  const rows = [
    meeting("d", "손상된 제목", "2026-12-28", [], { metadata_damaged: true }),
    meeting("p", "예정 제목", "2026-12-28", [], { participants_status: "planned" }),
    meeting("r", "진행 제목", "2026-12-28", [], { status: "recording" }),
    meeting("ok", "쓸 수 있는 제목", "2026-12-28", []),
  ];
  assert.deepEqual(titleRecommendations(rows, "").map(row => row.title), ["쓸 수 있는 제목"]);
});

test("attendee suggestions rank by title relevance, then frequency, then recency and resolve directory names", () => {
  const ranked = attendeeRecommendations(past, "협의", directory);
  assert.deepEqual(ranked.map(row => row.attendee), [
    { org: "예시기관", name: "예시 보람" },
    { org: "예시기관", name: "예시 가람 담당" },
    { org: "예시기관", name: "예시 나래" },
  ]);
  assert.equal(ranked[0].titleMatches, 4);
  assert.equal(ranked[0].count, 2);
  assert.equal(ranked[1].titleMatches, 2);
  assert.equal(ranked[1].count, 3);
});

test("attendee suggestions work without an organization directory and return empty on empty history", () => {
  const ranked = attendeeRecommendations(past, "", null);
  assert.deepEqual(ranked[0], {
    attendee: { org: "예시기관", name: "예시 가람" },
    count: 3, lastDate: "2026-12-24", titleMatches: 0,
  });
  assert.ok(ranked.some(row => row.attendee.org === "협력 기관"));
  assert.deepEqual(attendeeRecommendations([], "협의", directory), []);
  assert.deepEqual(titleRecommendations([], ""), []);
});

test("loading recommendations keeps no account data in browser storage and reflects the server's own scope", async () => {
  const storage = new Map<string, string>();
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => storage.get(k) ?? null,
    setItem: (k: string, v: string) => { storage.set(k, v); },
    removeItem: (k: string) => { storage.delete(k); },
  } });
  const originalFetch = globalThis.fetch;
  let requested = "";
  try {
    globalThis.fetch = (async (url: string | URL | Request) => {
      requested = String(url);
      return Response.json({ ok: true, sessions: [] });
    }) as typeof fetch;
    const sessions = await loadPrepSessions(AbortSignal.timeout(1000));
    assert.deepEqual(sessions, []);
    assert.deepEqual(titleRecommendations(sessions, ""), []);
    assert.deepEqual(attendeeRecommendations(sessions, "", directory), []);
    assert.equal(storage.size, 0, "no recommendation cache is written to browser storage");
    assert.equal(new URL(requested, "http://localhost").pathname, "/api/meetings/sessions");
  } finally {
    globalThis.fetch = originalFetch;
    if (original) Object.defineProperty(globalThis, "localStorage", original);
    else Reflect.deleteProperty(globalThis, "localStorage");
  }
});

test("counterexample: the same ranking returns the prior account's titles when its sessions are supplied", () => {
  const priorAccount = [meeting("a1", "이전 계정 전용 제목", "2026-12-20", [
    { org: "예시기관", names: ["예시 가람"] },
  ])];
  assert.deepEqual(titleRecommendations(priorAccount, "").map(row => row.title), ["이전 계정 전용 제목"]);
  assert.deepEqual(attendeeRecommendations(priorAccount, "", null).map(row => row.attendee.name), ["예시 가람"]);
});

test("applying a mixed selection requires a fresh match for both the person and the exact recent meeting", async t => {
  const picks: SuggestedAttendee[] = [
    { org: "예시기관", name: "예시 나래", source: "recommended" },
    { org: "예시기관", name: "예시 보람", source: { id: "s3" } },
  ];
  const group = meeting("s3", "사업 협의", "2020-01-02", [{ org: "예시기관", names: ["예시 보람"] }]);
  let rows = [past[1], group];
  t.mock.method(globalThis, "fetch", async () => Response.json({ sessions: rows, has_more: false }));
  const check = () => attendeesStillVisible(picks, directory, "target", "", AbortSignal.timeout(1000));
  assert.equal(await check(), true);
  rows = [group];
  assert.equal(await check(), false);
  rows = [past[1], { ...group, session_id: "other" }];
  assert.equal(await check(), false);
  rows = [];
  assert.equal(await check(), false);
});
