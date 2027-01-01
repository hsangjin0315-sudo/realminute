import { test } from "node:test";
import assert from "node:assert/strict";
import { dismissToast, toast, toastStore } from "./toast.ts";

const texts = () => toastStore.get().items.map((t) => [t.text, t.tone]);

test("a repeated message shows once, as the newest", () => {
  toastStore.set({ items: [] });
  toast("사진을 올렸습니다.");
  toast("관련 자료를 올렸습니다.");
  toast("사진을 올렸습니다.");
  assert.deepEqual(texts(), [["관련 자료를 올렸습니다.", "ok"], ["사진을 올렸습니다.", "ok"]]);
});

test("only the latest three stay and a dismissed one goes", () => {
  toastStore.set({ items: [] });
  for (const n of [1, 2, 3, 4]) toast(`알림 ${n}`, n === 4 ? "warn" : "ok");
  assert.deepEqual(texts(), [["알림 2", "ok"], ["알림 3", "ok"], ["알림 4", "warn"]]);
  dismissToast(toastStore.get().items[0].id);
  assert.deepEqual(texts(), [["알림 3", "ok"], ["알림 4", "warn"]]);
});

test("completions for different meetings keep their own destination", () => {
  toastStore.set({ items: [] });
  const opened: string[] = [];
  for (const sid of ["first", "second", "first"]) {
    toast("회의록 작성 완료", "meeting", { sid, detail: "같은 제목", open: () => opened.push(sid) });
  }
  for (const item of toastStore.get().items) item.context?.open?.();
  assert.deepEqual(opened, ["second", "first"]);
});
