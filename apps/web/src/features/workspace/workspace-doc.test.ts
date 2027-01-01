import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { followLiveVersion, wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function baseDoc(sid: string, body: string) {
  wsStore().set({
    sid,
    currentVariant: "main",
    docHtml: body,
    docFailed: false,
    docRaw: "",
    mdHref: "#",
    transcriptTxtHref: "#",
    transcriptSrtHref: "#",
    currentVersion: null,
    currentMinutesRaw: "",
    versionIndex: null,
  });
}

describe("workspace document selection binding", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a late html response for A does not overwrite B's document, title and links", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "");
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    let startedA!: () => void;
    const started = new Promise<void>((resolve) => { startedA = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const sid = u.searchParams.get("session_id") ?? u.searchParams.get("id");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        if (sid === "meeting-a") {
          startedA();
          await gateA;
          return Response.json({ ok: true, html: "<p>A body</p>", version: 7 });
        }
        return Response.json({ ok: true, html: "<p>B body</p>", version: 7 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: `${sid} title` } });
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: `${sid} raw`, version: 7 });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 7 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const pendingA = ops.refreshDoc("current", "main");
    await started;
    wsStore().set({ sid: "meeting-b" });
    await ops.refreshDoc("current", "main");
    assert.equal(wsStore().get().docHtml, "<p>B body</p>");
    releaseA();
    await pendingA;
    const cur = wsStore().get();
    assert.equal(cur.sid, "meeting-b");
    assert.equal(cur.docHtml, "<p>B body</p>");
    assert.equal(cur.currentMinutesRaw, "meeting-b raw");
    assert.match(cur.mdHref, /meeting-b/);
    assert.doesNotMatch(cur.docHtml, /A body/);
  });

  it("a late fallback minutes response for A does not clear B's document", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "");
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    let startedA!: () => void;
    const started = new Promise<void>((resolve) => { startedA = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const sid = u.searchParams.get("session_id") ?? u.searchParams.get("id");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        if (sid === "meeting-a") return Response.json({ ok: true });
        return Response.json({ ok: true, html: "<p>B body</p>", version: 7 });
      }
      if (path.endsWith("/minutes")) {
        if (sid === "meeting-a") {
          startedA();
          await gateA;
          return Response.json({ ok: true, minutes: "A raw", version: 7 });
        }
        return Response.json({ ok: true, minutes: "meeting-b raw", version: 7 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: `${sid} title` } });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 7 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const pendingA = ops.refreshDoc("current", "main");
    await started;
    wsStore().set({ sid: "meeting-b" });
    await ops.refreshDoc("current", "main");
    assert.equal(wsStore().get().docHtml, "<p>B body</p>");
    releaseA();
    await pendingA;
    const cur = wsStore().get();
    assert.equal(cur.sid, "meeting-b");
    assert.equal(cur.docHtml, "<p>B body</p>");
    assert.equal(cur.docRaw, "");
    assert.equal(cur.currentMinutesRaw, "meeting-b raw");
  });

  it("a late afterDocLoaded for A does not rewrite B's title, raw source and links", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "<p>A body</p>");
    wsStore().set({ currentVersion: 7, currentMinutesRaw: "meeting-a raw" });
    let releaseA!: () => void;
    const gateA = new Promise<void>((resolve) => { releaseA = resolve; });
    let startedA!: () => void;
    const started = new Promise<void>((resolve) => { startedA = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const sid = u.searchParams.get("session_id") ?? u.searchParams.get("id");
      const path = u.pathname;
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: `${sid} title` } });
      if (path.endsWith("/minutes")) {
        if (sid === "meeting-a") {
          startedA();
          await gateA;
        }
        return Response.json({ ok: true, minutes: `${sid} raw`, version: 7 });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 7 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const pendingA = ops.afterDocLoaded("main");
    await started;
    wsStore().set({
      sid: "meeting-b",
      docHtml: "<p>B body</p>",
      mdHref: "/api/meetings/minutes/download?session_id=meeting-b&version=7",
      currentMinutesRaw: "meeting-b raw",
    });
    releaseA();
    await pendingA;
    const cur = wsStore().get();
    assert.equal(cur.sid, "meeting-b");
    assert.equal(cur.docHtml, "<p>B body</p>");
    assert.equal(cur.currentMinutesRaw, "meeting-b raw");
    assert.match(cur.mdHref, /meeting-b/);
  });

  it("an external raw fallback preserves the requested numeric version", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "<p>v7 external</p>");
    wsStore().set({ currentVariant: "external", currentVersion: 7, currentMinutesRaw: "v7 main raw" });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const path = u.pathname;
      const version = u.searchParams.get("version");
      if (path.endsWith("/minutes/html")) {
        return Response.json({ ok: true });
      }
      if (path.endsWith("/compare")) {
        assert.equal(version, "6");
        return Response.json({ ok: true, external: "v6 external raw", version: 6 });
      }
      if (path.endsWith("/minutes")) {
        return Response.json({ ok: true, minutes: `v${version} main raw`, version: Number(version) });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) {
        return Response.json({ ok: true, session: { title: "meeting-a title" } });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: Number(version) });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await ops.refreshDoc(6, "external");
    const cur = wsStore().get();
    assert.equal(cur.docRaw, "v6 external raw");
    assert.equal(cur.docFailed, true);
    assert.equal(cur.currentVersion, 6);
    assert.equal(cur.currentMinutesRaw, "v6 main raw");
    assert.match(cur.mdHref, /version=6/);
    assert.match(cur.mdHref, /variant=external/);
  });

  it("a late main-variant response does not overwrite the external variant", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "");
    let releaseMain!: () => void;
    const gateMain = new Promise<void>((resolve) => { releaseMain = resolve; });
    let startedMain!: () => void;
    const started = new Promise<void>((resolve) => { startedMain = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        const variant = u.searchParams.get("variant") ?? "main";
        if (variant === "main") {
          startedMain();
          await gateMain;
          return Response.json({ ok: true, html: "<p>main body</p>", version: 7 });
        }
        return Response.json({ ok: true, html: "<p>external body</p>", version: 7 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) {
        return Response.json({ ok: true, session: { title: "meeting-a title" } });
      }
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "meeting-a raw", version: 7 });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 7 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const pendingMain = ops.refreshDoc("current", "main");
    await started;
    await ops.refreshDoc("current", "external");
    assert.equal(wsStore().get().docHtml, "<p>external body</p>");
    releaseMain();
    await pendingMain;
    const cur = wsStore().get();
    assert.equal(cur.docHtml, "<p>external body</p>");
    assert.match(cur.mdHref, /variant=external/);
  });

  it("a live session with a newer minutes version refreshes the open note", async () => {
    baseDoc("meeting-live", "<p>v1 body</p>");
    wsStore().set({
      currentVersion: 1,
      currentMinutesRaw: "v1 raw",
      versionIndex: { current_version: 1, versions: [{ version: 1 }] } as never,
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        return Response.json({ ok: true, html: "<p>v2 body BNEW-REPRO</p>", version: 2 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({
          ok: true,
          index: { current_version: 2, versions: [{ version: 1 }, { version: 2 }] },
          confirmed: null,
          auto_publish: false,
        });
      }
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "v2 raw BNEW-REPRO", version: 2 });
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: "meeting-live title" } });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 2 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const followed = await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 2 });
    assert.equal(followed, true);
    const cur = wsStore().get();
    assert.equal(cur.currentVersion, 2);
    assert.match(cur.docHtml, /BNEW-REPRO/);
    assert.equal(cur.versionIndex?.current_version, 2);
    assert.equal(cur.versionIndex?.versions.length, 2);
  });

  it("a live session at the known version leaves the open note alone", async () => {
    baseDoc("meeting-live", "<p>v1 body</p>");
    wsStore().set({
      currentVersion: 1,
      currentMinutesRaw: "v1 raw",
      versionIndex: { current_version: 1, versions: [{ version: 1 }] } as never,
    });
    let calls = 0;
    mock.method(globalThis, "fetch", async () => {
      calls += 1;
      return Response.json({ ok: true });
    });
    assert.equal(await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 1 }), false);
    assert.equal(await followLiveVersion({ session_id: "other-meeting", minutes_current_version: 2 }), false);
    assert.equal(await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 0 }), false);
    assert.equal(calls, 0);
    assert.equal(wsStore().get().currentVersion, 1);
  });

  it("a pinned old version keeps its text but refreshes the version list", async () => {
    baseDoc("meeting-live", "<p>v1 body</p>");
    wsStore().set({
      currentVersion: 1,
      currentMinutesRaw: "v1 raw",
      versionIndex: { current_version: 2, versions: [{ version: 1 }, { version: 2 }] } as never,
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      if (u.pathname.endsWith("/minutes/versions")) {
        return Response.json({
          ok: true,
          index: { current_version: 3, versions: [{ version: 1 }, { version: 2 }, { version: 3 }] },
          confirmed: null,
          auto_publish: false,
        });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    });
    const followed = await followLiveVersion({ session_id: "meeting-live", minutes_current_version: 3 });
    assert.equal(followed, true);
    const cur = wsStore().get();
    assert.equal(cur.currentVersion, 1);
    assert.equal(cur.docHtml, "<p>v1 body</p>");
    assert.equal(cur.versionIndex?.current_version, 3);
  });

  it("a failed document load surfaces the server reason instead of an empty note, and retry recovers", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "");
    wsStore().set({ currentVersion: 2 });
    mock.method(globalThis, "fetch", async () => new Response(
      JSON.stringify({ ok: false, error: "DB 읽기 실패" }), { status: 500 },
    ));
    await ops.refreshDoc("current", "main");
    const failed = wsStore().get();
    assert.equal(failed.docHtml, "");
    assert.equal(failed.docRaw, "");
    assert.equal(failed.docFailed, false);
    assert.match(failed.docError, /DB 읽기 실패/);
    assert.equal(!!(failed.docHtml || failed.docRaw), false);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) return Response.json({ ok: true, html: "<p>v2 body</p>", version: 2 });
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "v2 raw", version: 2 });
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: { versions: [{ version: 2 }] }, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 2 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await ops.refreshDoc("current", "main");
    const recovered = wsStore().get();
    assert.equal(recovered.docHtml, "<p>v2 body</p>");
    assert.equal(recovered.docError, "");
    assert.equal(recovered.docFailed, false);
  });

  it("a versions failure does not wipe a known version list while the document error stays", async () => {
    const ops = wsOp();
    baseDoc("meeting-a", "<p>v2 body</p>");
    const known = { versions: [{ version: 2 }] };
    wsStore().set({ currentVersion: 2, versionIndex: known as never, docError: "" });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url as string, "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) return Response.json({ ok: true, html: "<p>v2 body</p>", version: 2 });
      if (path.endsWith("/minutes")) return Response.json({ ok: true, minutes: "v2 raw", version: 2 });
      if (path.endsWith("/minutes/versions")) {
        return new Response(JSON.stringify({ ok: false, error: "DB 읽기 실패" }), { status: 500 });
      }
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 2 });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await ops.refreshDoc("current", "main");
    const cur = wsStore().get();
    assert.equal(cur.docHtml, "<p>v2 body</p>");
    assert.deepEqual(cur.versionIndex, known);
  });
});
