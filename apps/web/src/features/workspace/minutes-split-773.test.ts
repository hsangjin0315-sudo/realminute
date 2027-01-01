import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { joinMinutesHeader, minutesOffset, splitMinutesHeader } from "./minutes-split.ts";

const DOC_A =
  "# 테스트 회의 A\n-테스트 사업\n\n2026-09-13. 테스트 작성;\n\n" +
  "## 회의 개요\n- 목적: A 협의 — 쟁점 확인\n- 일시: 2026-09-12 10:00~10:30\n- 장소: 화상회의\n" +
  "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n" +
  "## 주요 결정사항 및 합의사항\n- A 결정을 합의함\n\n" +
  "## 향후 계획(안)\n- A 과제 (테스트 기관)\n  - 세부 내용\n\n" +
  "## [붙임] 상세회의록\n### 안건 1: A\n- 세부 내용\n";

function insertBelowFirstHeading(body: string, line: string): string {
  const lines = body.split("\n");
  const h = lines.findIndex((l) => /^##\s/.test(l));
  assert.ok(h >= 0, "body should keep the first section heading");
  lines.splice(h + 1, 0, line);
  return lines.join("\n");
}

function assertRoundTrip(saved: string, editedBody: string): void {
  assert.equal(splitMinutesHeader(saved).body, editedBody);
  assert.equal(joinMinutesHeader(splitMinutesHeader(saved).parts, splitMinutesHeader(saved).body), saved);
  for (let i = 0; i <= editedBody.length; i++) {
    const source = minutesOffset(saved, i, true);
    assert.equal(minutesOffset(saved, source, false), i);
    if (i < editedBody.length) assert.equal(saved[source], editedBody[i]);
  }
}

describe("minutes header reinsertion", () => {
  it("keeps a line typed below the first heading above the reattached hidden lines", () => {
    const { body, parts } = splitMinutesHeader(DOC_A);
    assert.ok(body.startsWith("## 회의 개요\n- 목적: A 협의"));
    const edited = insertBelowFirstHeading(body, "둘째줄메모");
    const saved = joinMinutesHeader(parts, edited);
    const order = ["## 회의 개요", "둘째줄메모", "- 목적: A 협의", "- 일시:", "- 장소:", "- 참석자:", "테스트 기관"];
    let prev = -1;
    for (const marker of order) {
      const idx = saved.indexOf(marker);
      assert.ok(idx > prev, `${marker} should stay after the previous lines`);
      prev = idx;
    }
    assertRoundTrip(saved, edited);
  });

  it("keeps a line typed between a visible item and the hidden block next to it", () => {
    const { body, parts } = splitMinutesHeader(DOC_A);
    const lines = body.split("\n");
    const purpose = lines.findIndex((l) => l.startsWith("- 목적:"));
    assert.ok(purpose >= 0);
    lines.splice(purpose + 1, 0, "중간메모");
    const edited = lines.join("\n");
    const saved = joinMinutesHeader(parts, edited);
    const purposeIdx = saved.indexOf("- 목적: A 협의");
    const memoIdx = saved.indexOf("중간메모");
    const hiddenIdx = saved.indexOf("- 일시:");
    assert.ok(purposeIdx < memoIdx && memoIdx < hiddenIdx, "the typed line should stay with its neighbours");
    assertRoundTrip(saved, edited);
  });

  it("does not swap concurrent edits at the top and at the end", () => {
    const { body, parts } = splitMinutesHeader(DOC_A);
    const edited = `${insertBelowFirstHeading(body, "B가 고친 첫머리")}\n- A가 추가한 줄\n`;
    const saved = joinMinutesHeader(parts, edited);
    assert.ok(saved.indexOf("B가 고친 첫머리") < saved.indexOf("- 일시:"));
    assert.ok(saved.endsWith("- A가 추가한 줄\n") || saved.endsWith("- A가 추가한 줄"));
    assert.ok(saved.indexOf("- 목적: A 협의") < saved.indexOf("- 일시:"));
    assertRoundTrip(saved, edited);
  });

  it("keeps hidden lines inside the first section when their anchor line is deleted", () => {
    const { body, parts } = splitMinutesHeader(DOC_A);
    const edited = body.split("\n").filter((l) => !l.startsWith("- 목적:")).join("\n");
    const saved = joinMinutesHeader(parts, edited);
    assert.ok(saved.indexOf("- 일시:") < saved.indexOf("## 주요 결정사항"));
    assertRoundTrip(saved, edited);
  });
});
