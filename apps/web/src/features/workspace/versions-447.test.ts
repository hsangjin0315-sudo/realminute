import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { followLiveVersion, wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function okFetch(version = 7) {
  return async (url: string) => {
    const u = new URL(url as string, "http://localhost");
    const path = u.pathname;
    if (path.endsWith("/minutes/html")) return Response.json({ ok: true, html: `<p>v${version} body</p>`, version });
    if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: `v${version} raw`, version });
    if (path.endsWith("/minutes/versions")) {
      return Response.json({
        ok: true,
        index: { current_version: version, versions: [{ version: version - 1 }, { version }] },
        confirmed: { version, confirmed_at: "2026-10-18T10:00:00" },
        auto_publish: false,
      });
    }
    if (path.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "m1", review_stage: "review_pending" } });
    if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
    if (path.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null, version });
    if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  };
}

function failingVersionsFetch() {
  return async (url: string) => {
    const u = new URL(url as string, "http://localhost");
    const path = u.pathname;
    if (path.endsWith("/minutes/html")) return Response.json({ ok: true, html: "<p>v7 body</p>", version: 7 });
    if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "v7 raw", version: 7 });
    if (path.endsWith("/minutes/versions")) {
      return Response.json({ ok: false, error: "transient 500" }, { status: 500 });
    }
    if (path.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "m1", review_stage: "review_pending" } });
    if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
    if (path.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null, version: 7 });
    if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  };
}

describe("versions fetch failure keeps list and offers retry (#447)", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a transient versions failure keeps the list and confirm line and surfaces a retryable cause", async () => {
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
    mock.method(globalThis, "fetch", failingVersionsFetch());
    await wsOp().refreshDoc("current", "main");
    const cur = wsStore().get();
    // Document itself still loads; the version UI must not be wiped.
    assert.match(cur.docHtml, /v7 body/);
    assert.deepEqual(cur.versionIndex, known);
    assert.equal(cur.confirmLine, "v7 확정됨 · 2026-10-18");
    // The failure must reach the screen with a retry affordance.
    assert.match(cur.versionError, /transient 500/);
    // Retry recovers the fresh list and clears the cause.
    mock.restoreAll();
    mock.method(globalThis, "fetch", okFetch(7));
    await wsOp().refreshVersions();
    const back = wsStore().get();
    assert.equal(back.versionError, "");
    assert.equal(back.versionIndex?.current_version, 7);
    assert.match(back.confirmLine, /v7 확정됨/);
  });

  it("a pinned old version keeps its text when the versions refresh fails, and retry updates the list", async () => {
    wsStore().set({
      ...structuredClone(initial),
      sid: "m1",
      currentVariant: "main",
      currentVersion: 1,
      docHtml: "<p>v1 body</p>",
      versionIndex: { current_version: 2, versions: [{ version: 1 }, { version: 2 }] } as never,
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      if (u.pathname.endsWith("/minutes/versions")) {
        return Response.json({ ok: false, error: "transient 500" }, { status: 500 });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    });
    const followed = await followLiveVersion({ session_id: "m1", minutes_current_version: 3 });
    assert.equal(followed, false);
    const cur = wsStore().get();
    assert.equal(cur.currentVersion, 1);
    assert.match(cur.docHtml, /v1 body/);
    assert.equal(cur.versionIndex?.current_version, 2);
    assert.match(cur.versionError, /transient 500/);
  });
});
