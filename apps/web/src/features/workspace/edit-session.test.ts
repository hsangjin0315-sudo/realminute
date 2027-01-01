// 회의 바꾸기: 전의 공유 문서를 새 방에 섞지 않는다(#338).
// 빈 B방에 A글이 들어가거나, 글 있는 B방에서 두 문서가 섞이면 안 된다.
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsStore } from "./workspace-store.ts";
import { __editTest, editStore } from "./edit-store.ts";
import { openShared } from "./coedit-core.ts";

function openEdit(sid: string, original: string): void {
  wsStore().set({ sid, currentVersion: 1, currentMinutesRaw: original });
  editStore().set({
    open: true, sid, base: 1, original, text: original,
    shared: true, busy: true, msg: "",
  });
}

describe("switching meetings while editing", () => {
  beforeEach(() => {
    (globalThis as unknown as Record<string, unknown>).document ??= { getElementById: () => null };
    mock.method(globalThis, "fetch", async () =>
      Response.json({ ok: true, html: "", errors: [] }));
    __editTest.reset();
  });
  afterEach(() => {
    mock.restoreAll();
    __editTest.reset();
  });

  it("an empty meeting B does not receive meeting A's text", () => {
    openEdit("meeting-a", "A minutes text");
    __editTest.handle({ t: "edit.state", sid: "meeting-a", base: 1, updates: [], seed: true });
    assert.equal(__editTest.text(), "A minutes text");

    // 목록에서 B를 골라 편집을 시작하고, 빈 B방의 edit.state가 온다.
    openEdit("meeting-b", "B minutes text");
    __editTest.handle({ t: "edit.state", sid: "meeting-b", base: 1, updates: [], seed: true });

    assert.equal(__editTest.sid(), "meeting-b");
    assert.equal(__editTest.text(), "B minutes text");
  });

  it("a populated meeting B is not mixed with meeting A's document", () => {
    openEdit("meeting-a", "A minutes text");
    __editTest.handle({ t: "edit.state", sid: "meeting-a", base: 1, updates: [], seed: true });
    assert.equal(__editTest.text(), "A minutes text");

    // B방에는 다른 사람이 쓴 글이 쌓여 있다.
    const bSeed = openShared([], true, "B existing text").seedUpdate!;
    openEdit("meeting-b", "B minutes text");
    __editTest.handle({ t: "edit.state", sid: "meeting-b", base: 1, updates: [bSeed], seed: false });

    assert.equal(__editTest.sid(), "meeting-b");
    assert.equal(__editTest.text(), "B existing text");
  });
});
