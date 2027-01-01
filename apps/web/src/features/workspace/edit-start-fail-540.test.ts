// 편집 열기 실패를 화면에 보인다(#540). 원문을 읽지 못하면 닫은 채로 msg만
// 남기지 않고, 잠긴 편집기를 열어 실패 사유와 다시 열기를 보인다.
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";

const SID = "synthetic-edit-open";
const FAILURE = "synthetic DB read failure";
const MINUTES = "Synthetic recovered minutes";
let failMinutes = true;

function minutesUrl(url: string): boolean {
  return String(url).includes("/api/meetings/minutes?");
}

describe("failed edit open stays visible with retry (#540)", () => {
  beforeEach(() => {
    (globalThis as unknown as Record<string, unknown>).document ??= { getElementById: () => null };
    failMinutes = true;
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).includes("/api/meetings/minutes/preview")) {
        return Response.json({ ok: true, html: "", errors: [] });
      }
      if (minutesUrl(url) && failMinutes) {
        return Response.json({ ok: false, error: FAILURE }, { status: 500 });
      }
      return Response.json({ ok: true, minutes: MINUTES, version: 2 });
    });
    __editTest.reset();
    wsStore().set({ sid: SID, currentVersion: 2, currentMinutesRaw: "" });
  });
  afterEach(() => {
    mock.restoreAll();
    __editTest.reset();
  });

  it("opens the editor locked with the load failure shown", async () => {
    await editOp().start();
    const st = editStore().get();
    assert.equal(st.open, true);
    assert.equal(st.resetPending, true);
    assert.equal(st.busy, false);
    assert.equal(st.sid, SID);
    assert.equal(st.base, 2);
    assert.match(st.msg, /원문을 불러오지 못했습니다/);
    assert.match(st.msg, new RegExp(FAILURE));
  });

  it("retry after a transient failure opens the minutes", async () => {
    await editOp().start();
    assert.equal(editStore().get().open, true);
    failMinutes = false;
    await editOp().retryReset(editStore().get().generation);
    const st = editStore().get();
    assert.equal(st.open, true);
    assert.equal(st.resetPending, false);
    assert.equal(st.original, MINUTES);
    assert.equal(st.text, MINUTES);
    assert.equal(st.msg, "");
  });
});
