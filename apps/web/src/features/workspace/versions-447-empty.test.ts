import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

/** The real server's no-minutes answer (web.py minutes/versions: 404 + this message). */
const NO_MINUTES = "작성된 회의록이 아직 없습니다.";
const noMinutes = () => Response.json({ ok: false, error: NO_MINUTES }, { status: 404 });

describe("empty meeting without minutes is not a versions failure (#447 review)", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("an empty meeting with the real no-minutes 404 shows no versions alert", async () => {
    wsStore().set({ ...structuredClone(initial), sid: "m1", currentVariant: "main" });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url as string, "http://localhost").pathname;
      if (path.endsWith("/minutes/html")) return noMinutes();
      if (path.endsWith("/minutes")) return noMinutes();
      if (path.endsWith("/minutes/versions")) return noMinutes();
      if (path.endsWith("/session")) {
        return Response.json({ ok: true, session: { session_id: "m1", review_stage: "idle" } });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null });
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await wsOp().refreshDoc("current", "main");
    const cur = wsStore().get();
    // Empty meeting: no document failure and, crucially, no versions alert to retry.
    assert.equal(cur.docHtml, "");
    assert.equal(cur.docError, "");
    assert.equal(cur.versionIndex, null);
    assert.equal(cur.confirmLine, "");
    assert.equal(cur.versionError, "");
    // Retrying the list alone repeats the same expected 404, so it must stay quiet too.
    await wsOp().refreshVersions();
    const back = wsStore().get();
    assert.equal(back.versionError, "");
    assert.equal(back.versionIndex, null);
  });

  it("a versions 404 with previously loaded minutes keeps the list and reports the failure", async () => {
    const known = { versions: [{ version: 7 }, { version: 6 }], current_version: 7 };
    wsStore().set({
      ...structuredClone(initial),
      sid: "m1",
      currentVariant: "main",
      currentVersion: 7,
      docHtml: "<p>v7 body</p>",
      versionIndex: known as never,
      confirmed: { version: 7, confirmed_at: "2026-10-18T10:00:00" } as never,
      confirmLine: "v7 확정됨 · 2026-10-18",
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url as string, "http://localhost").pathname;
      if (path.endsWith("/minutes/html")) return Response.json({ ok: true, html: "<p>v7 body</p>", version: 7 });
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "v7 raw", version: 7 });
      if (path.endsWith("/minutes/versions")) return noMinutes();
      if (path.endsWith("/session")) {
        return Response.json({ ok: true, session: { session_id: "m1", review_stage: "review_pending" } });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 7 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await wsOp().refreshDoc("current", "main");
    const cur = wsStore().get();
    assert.deepEqual(cur.versionIndex, known);
    assert.equal(cur.confirmLine, "v7 확정됨 · 2026-10-18");
    assert.match(cur.versionError, /작성된 회의록이 아직 없습니다/);
  });
});
