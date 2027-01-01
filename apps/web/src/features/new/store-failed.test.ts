// 이 기기 보관 실패 경고: 녹음 중 조각을 IndexedDB에 넣지 못하면 상태 막대가 위험 경고를 띄운다.
import { it } from "node:test";
import assert from "node:assert/strict";
import { statusBarModel } from "./note-view.ts";
import { STORE_FAILED_TEXT } from "./flow.ts";

const base = { isRecording: true, stateText: "", micText: "", recNotice: "" };

it("보관에 실패하면 위험 경고를 띄운다", () => {
  const m = statusBarModel({ ...base, storeFailed: true });
  assert.equal(m.tone, "danger");
  assert.ok(m.messages.some((x) => x.key === "store" && x.text === STORE_FAILED_TEXT));
});

it("보관이 되면 경고가 없다", () => {
  const m = statusBarModel({ ...base, storeFailed: false });
  assert.ok(!m.messages.some((x) => x.key === "store"));
});
