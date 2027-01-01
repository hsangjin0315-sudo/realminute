import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

async function typeShownLabel(): Promise<void> {
  const { deleteConfirmPhrase, onDeleteInputChanged, pastStore } = await import("./past-store.ts");
  const d = pastStore.get().deleteDlg;
  onDeleteInputChanged(deleteConfirmPhrase(d.title, d.sid));
}

describe("delete keeps the true empty title for legacy meetings (#1065)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
  });

  it("a session payload without a title key confirms with the empty display title", async () => {
    const sid = "legacy-no-title-1065";
    const seen: unknown[] = [];
    globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
      if (String(url).includes("/api/meetings/delete")) {
        const confirmTitle = (JSON.parse(String(init?.body)) as { confirm_title?: unknown }).confirm_title;
        seen.push(confirmTitle);
        if (confirmTitle !== "") {
          return Response.json({ ok: false, error: "회의명이 일치하지 않습니다." }, { status: 400 });
        }
        return Response.json({ ok: true, session_id: sid }, { status: 200 });
      }
      return Response.json({ ok: true, session: { session_id: sid } });
    }) as typeof fetch;
    const { openDeleteForCurrent, onDeleteConfirm, pastStore } = await import("./past-store.ts");
    pastStore.set({ viewSid: sid });
    await openDeleteForCurrent();
    assert.equal(pastStore.get().deleteDlg.title, "");
    await typeShownLabel();
    await onDeleteConfirm();
    assert.deepEqual(seen, [""]);
    assert.equal(pastStore.get().deleteDlg.error, "");
    assert.equal(pastStore.get().deleteDlg.open, false);
  });

  it("a null title or a failed session read never falls back to the session id", async () => {
    const { openDeleteForCurrent, onDeleteConfirm, pastStore } = await import("./past-store.ts");
    for (const [sid, session] of [
      ["legacy-null-title-1065", { session_id: "legacy-null-title-1065", title: null }],
      ["legacy-missing-title-1065", { session_id: "legacy-missing-title-1065" }],
    ] as Array<[string, Record<string, unknown>]>) {
      const seen: unknown[] = [];
      globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
        if (String(url).includes("/api/meetings/delete")) {
          const confirmTitle = (JSON.parse(String(init?.body)) as { confirm_title?: unknown }).confirm_title;
          seen.push(confirmTitle);
          if (confirmTitle !== "") {
            return Response.json({ ok: false, error: "회의명이 일치하지 않습니다." }, { status: 400 });
          }
          return Response.json({ ok: true, session_id: sid }, { status: 200 });
        }
        return Response.json({ ok: true, session });
      }) as typeof fetch;
      pastStore.set({ viewSid: sid });
      await openDeleteForCurrent();
      await typeShownLabel();
      await onDeleteConfirm();
      assert.deepEqual(seen, [""], `confirm must be empty for ${sid}`);
      assert.equal(pastStore.get().deleteDlg.error, "");
    }
    const failingSid = "legacy-unreadable-1065";
    const seen: unknown[] = [];
    globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
      if (String(url).includes("/api/meetings/delete")) {
        const confirmTitle = (JSON.parse(String(init?.body)) as { confirm_title?: unknown }).confirm_title;
        seen.push(confirmTitle);
        if (confirmTitle !== "") {
          return Response.json({ ok: false, error: "회의명이 일치하지 않습니다." }, { status: 400 });
        }
        return Response.json({ ok: true, session_id: failingSid }, { status: 200 });
      }
      if (String(url).includes("/api/meetings/session")) throw new Error("network down");
      return Response.json({ ok: true, sessions: [], total: 0 }, { status: 200 });
    }) as typeof fetch;
    pastStore.set({ viewSid: failingSid });
    await openDeleteForCurrent();
    await typeShownLabel();
    await onDeleteConfirm();
    assert.deepEqual(seen, [""]);
    assert.equal(pastStore.get().deleteDlg.error, "");
  });

  it("a real title still passes through untouched", async () => {
    const sid = "titled-1065";
    const seen: unknown[] = [];
    globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
      if (String(url).includes("/api/meetings/delete")) {
        const confirmTitle = (JSON.parse(String(init?.body)) as { confirm_title?: unknown }).confirm_title;
        seen.push(confirmTitle);
        return Response.json({ ok: true, session_id: sid }, { status: 200 });
      }
      return Response.json({ ok: true, session: { session_id: sid, title: "주간 회의" } });
    }) as typeof fetch;
    const { openDeleteForCurrent, onDeleteConfirm, pastStore } = await import("./past-store.ts");
    pastStore.set({ viewSid: sid });
    await openDeleteForCurrent();
    assert.equal(pastStore.get().deleteDlg.title, "주간 회의");
    await typeShownLabel();
    await onDeleteConfirm();
    assert.deepEqual(seen, ["주간 회의"]);
    assert.equal(pastStore.get().deleteDlg.error, "");
  });
});
