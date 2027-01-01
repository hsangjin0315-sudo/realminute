import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

function fakeServer(sid: string, initialTitle: string) {
  const server = { title: initialTitle, deleted: [] as string[] };
  globalThis.fetch = (async (url: unknown, init?: { body?: string }) => {
    if (String(url).includes("/api/meetings/delete")) {
      const body = JSON.parse(String(init?.body)) as { session_id: string; confirm_title: unknown };
      if (body.confirm_title !== server.title) {
        return Response.json({ ok: false, error: "회의명이 일치하지 않습니다." }, { status: 400 });
      }
      server.deleted.push(body.session_id);
      return Response.json({ ok: true, session_id: sid });
    }
    if (String(url).includes("/api/meetings/session?")) {
      return Response.json({ ok: true, session: { session_id: sid, title: server.title } });
    }
    return Response.json({ ok: true, sessions: [], total: 0 });
  }) as typeof fetch;
  return server;
}

describe("discarding a short recording deletes it under the server's title", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0, clearTimeout: () => {}, addEventListener: () => {}, removeEventListener: () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
  });

  async function discard(sid: string) {
    const { onShortDiscard } = await import("./flow.ts");
    const { flowStore } = await import("./flow-store.ts");
    const past = await import("../past/past-store.ts");
    flowStore.set({ recordingSid: sid });
    onShortDiscard();
    await new Promise((done) => setImmediate(done));
    assert.equal(past.pastStore.get().deleteDlg.sid, sid);
    return past;
  }

  for (const [name, title, shown] of [
    ["untitled", "", "제목 없는 회의"],
    ["titled", "주간 회의", "주간 회의"],
    ["titled with stored padding", " 주간 회의 ", "주간 회의"],
  ] as const) {
    it(`${name}: shows the name and deletes only that meeting`, async () => {
      const sid = `short-${name}`;
      const server = fakeServer(sid, title);
      const past = await discard(sid);
      const d = past.pastStore.get().deleteDlg;
      assert.equal(past.deleteConfirmPhrase(d.title, d.sid), shown);
      await past.onDeleteConfirm();
      assert.equal(past.pastStore.get().deleteDlg.error, "");
      assert.deepEqual(server.deleted, [sid]);
    });
  }

  it("a rename after the dialog opened (another tab) is refused", async () => {
    const sid = "short-renamed-under-dialog";
    const server = fakeServer(sid, "");
    const past = await discard(sid);
    server.title = "다른 탭에서 붙인 이름";
    await past.onDeleteConfirm();
    assert.match(past.pastStore.get().deleteDlg.error, /회의명이 일치하지 않습니다/);
    assert.deepEqual(server.deleted, []);
  });
});
