import { test } from "node:test";
import assert from "node:assert/strict";
import { clockMinutes, combineSaveText, saveKind } from "./save-state.ts";

test("kinds", () => {
  assert.equal(saveKind(""), "idle");
  assert.equal(saveKind("저장됨 오후 03:12"), "saved");
  assert.equal(saveKind("저장 중…"), "saving");
  assert.equal(saveKind("저장 안 됨 — 다시 저장하는 중입니다."), "failed");
  assert.equal(saveKind("저장하지 못했습니다. 다시 시도합니다."), "failed");
  assert.equal(saveKind("저장 확인 안 됨 — 이전 전송 결과를 알 수 없어"), "failed");
  assert.equal(saveKind("이 회의는 휴지통으로 옮겨졌습니다."), "failed");
  assert.equal(saveKind("뜻밖의 문구"), "failed");
});

test("worst state wins, either side", () => {
  assert.equal(combineSaveText("저장됨 오후 03:12", "저장 안 됨"), "저장 안 됨");
  assert.equal(combineSaveText("저장하지 못했습니다: 연결 오류", "저장됨 오후 03:12"), "저장하지 못했습니다: 연결 오류");
  assert.equal(combineSaveText("저장 중…", "저장됨 오후 03:12"), "저장 중…");
  assert.equal(combineSaveText("저장됨 오후 03:12", "저장 중…"), "저장 중…");
  assert.equal(combineSaveText("저장 중…", "저장 안 됨"), "저장 안 됨");
  assert.equal(combineSaveText("", ""), "");
  assert.equal(combineSaveText("", "저장됨 오전 09:05"), "저장됨 오전 09:05");
});

test("saved: the later time wins across noon", () => {
  assert.equal(combineSaveText("저장됨 오전 11:59", "저장됨 오후 12:01"), "저장됨 오후 12:01");
  assert.equal(combineSaveText("저장됨 오후 12:01", "저장됨 오전 11:59"), "저장됨 오후 12:01");
  assert.equal(combineSaveText("저장됨 15:30", "저장됨 09:10"), "저장됨 15:30");
  assert.equal(clockMinutes("저장됨 오전 12:05"), 5);
  assert.equal(clockMinutes("저장됨"), -1);
});
