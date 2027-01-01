import { test } from "node:test";
import assert from "node:assert/strict";
import { uploadFailureText } from "./meeting-files.ts";

test("a failed upload keeps its cause and tells how to retry", () => {
  const text = uploadFailureText("사진", ["site.jpg: disk full"], 0, "");
  assert.match(text, /site\.jpg: disk full/);
  assert.match(text, /다시 선택/);
});

test("a partial failure keeps the cause and notes the landed rest", () => {
  const text = uploadFailureText("사진", ["b.jpg: disk full"], 1, "");
  assert.match(text, /b\.jpg: disk full/);
  assert.match(text, /나머지/);
  assert.match(text, /다시 선택/);
});

test("held files stay mentioned alongside the failure and the retry", () => {
  const text = uploadFailureText("사진", ["b.jpg: disk full"], 0, "사진 1건은 클라우드가 받아 두었습니다.");
  assert.match(text, /클라우드/);
  assert.match(text, /b\.jpg: disk full/);
  assert.match(text, /다시 선택/);
});

test("related materials use the same cause and retry shape", () => {
  const text = uploadFailureText("관련 자료", ["agenda.pdf: disk full"], 0, "");
  assert.match(text, /agenda\.pdf: disk full/);
  assert.match(text, /다시 선택/);
});
