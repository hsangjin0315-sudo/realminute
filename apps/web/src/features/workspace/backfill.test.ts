// 직접 편집·백필 순수 함수 시험(node --test).
import assert from "node:assert/strict";
import { test } from "node:test";
import { backfillSummary, draftKey, needsWikiRefresh } from "./backfill.ts";
import { findStaleDraft, parseDraftKey } from "./backfill.ts";
import { versionLabel } from "../../lib/format.ts";

const label = (id: string) => ({ meeting_public_kr_v3: "공공 회의록 표준" } as Record<string, string>)[id] ?? id;

test("draftKey: 세션·기준 판본마다 따로 보관한다", () => {
  assert.equal(draftKey("s1", 3), "enp-minute:edit:s1:v3");
  assert.notEqual(draftKey("s1", 3), draftKey("s1", 4));
});

test("backfillSummary: 판본·제목·HWPX·위키를 한 줄씩", () => {
  const lines = backfillSummary({
    version: 6, base_version: 5, title: "바뀐 회의명", title_changed: true,
    hwpx: [{ template: "meeting_public_kr_v3", ok: true }, { template: "x", ok: false, error: "실패" }],
    wiki_reflected_version: 3,
  }, false, label);
  assert.equal(lines[0], "저장 완료: 새 판본 v6 (v5 기준 수정).");
  assert.ok(lines.some((l) => l.includes("「바뀐 회의명」")));
  assert.ok(lines.some((l) => l.includes("다시 만들었습니다: 공공 회의록 표준")));
  assert.ok(lines.some((l) => l.includes("실패: x")));
  assert.ok(lines.some((l) => l.includes("위키")));
});

test("backfillSummary: 바뀐 것이 판본뿐이면 한 줄, 팀 서버판은 위키 줄 없음", () => {
  const base = { version: 2, base_version: 1 };
  assert.equal(backfillSummary(base, false, label).length, 1);
  assert.equal(backfillSummary({ ...base, wiki_existing: true }, true, label).length, 1);
});

test("needsWikiRefresh: 반영 이력이나 기존 문서 연결이 있을 때만, 팀 서버판은 아님", () => {
  assert.equal(needsWikiRefresh({ version: 2, base_version: 1 }, false), false);
  assert.equal(needsWikiRefresh({ version: 2, base_version: 1, wiki_reflected_version: 1 }, false), true);
  assert.equal(needsWikiRefresh({ version: 2, base_version: 1, wiki_existing: true }, false), true);
  assert.equal(needsWikiRefresh({ version: 2, base_version: 1, wiki_reflected_version: 1 }, true), false);
});

test("parseDraftKey: 보관 열쇠를 세션·기준 판본으로 푼다", () => {
  assert.deepEqual(parseDraftKey(draftKey("s1", 3)), { sid: "s1", base: 3 });
  assert.deepEqual(parseDraftKey("enp-minute:edit:s1:v3"), { sid: "s1", base: 3 });
  assert.equal(parseDraftKey("junk"), null);
  assert.equal(parseDraftKey("enp-minute:edit:s1"), null);
});

test("findStaleDraft: 낡은 기준 판본의 초안을 버리지 않고 찾아준다", () => {
  // 새 판본 기준으로 열었는데 낡은 기준의 초안만 있을 때: 그 초안을 건넨다.
  assert.equal(findStaleDraft([draftKey("s1", 4)], "s1", 5), draftKey("s1", 4));
  // 여러 개면 가장 새 기준의 초안을 먼저 건넨다.
  assert.equal(
    findStaleDraft([draftKey("s1", 2), draftKey("s1", 4), draftKey("s1", 3)], "s1", 5),
    draftKey("s1", 4),
  );
  // 현재 기준 초안·다른 회의·잡동사니는 건너뛴다.
  assert.equal(findStaleDraft([draftKey("s1", 5)], "s1", 5), null);
  assert.equal(findStaleDraft([draftKey("s2", 4)], "s1", 5), null);
  assert.equal(findStaleDraft(["junk", draftKey("s1", 5)], "s1", 5), null);
  assert.equal(findStaleDraft([], "s1", 5), null);
});

test("findStaleDraft does not rebase a future draft onto an older version", () => {
  assert.equal(findStaleDraft([draftKey("s1", 6)], "s1", 5), null);
});

test("separate recovery copies keep their meeting and base and can be found at the current base", () => {
  const copy = `${draftKey("s1", 3)}:copy:demo-copy`;
  assert.deepEqual(parseDraftKey(copy), { sid: "s1", base: 3 });
  assert.equal(parseDraftKey(`${draftKey("s1", 3)}:copy:`), null);
  assert.equal(findStaleDraft([copy], "s1", 4), copy);
  assert.equal(findStaleDraft([copy], "s1", 3), null);
  assert.equal(findStaleDraft([copy], "s1", 3, true), copy);
  assert.equal(findStaleDraft([copy], "s1", 2, true), null);
  assert.equal(findStaleDraft([copy], "s2", 4, true), null);
});

test("recovery offers only the signed-in account's draft for a shared meeting", () => {
  const old = `${draftKey("demo-meeting", 5)}:copy:shared-legacy`;
  const alice = draftKey("demo-meeting", 2, "demo-alice");
  const bob = `${draftKey("demo-meeting", 4, "demo-bob")}:copy:shared-current`;
  const keys = [old, bob, alice];
  assert.equal(findStaleDraft(keys, "demo-meeting", 5, true, "demo-alice"), alice);
  assert.equal(findStaleDraft(keys, "demo-meeting", 5, true, "demo-bob"), bob);
  assert.equal(findStaleDraft(keys, "demo-meeting", 5, true, "demo-guest"), null);
  assert.equal(parseDraftKey(old, "demo-alice"), null);
});

test("versionLabel: 사람 수정본은 검토 꼬리표 대신 직접 수정", () => {
  assert.equal(
    versionLabel({ version: 6, origin: "user_edit", base_version: 5 }, 6),
    "판본 v6 · 현재 · 직접 수정(v5→v6)",
  );
});
