import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
import { contextSourceLabel } from "./context-label.ts";

const initial = structuredClone(wsStore().get());

function stubClipboard(impl: (text: string) => Promise<void>): { calls: () => number } {
  let calls = 0;
  Object.defineProperty(globalThis, "navigator", {
    value: { clipboard: { writeText: async (text: string) => { calls += 1; await impl(text); } } },
    configurable: true,
    writable: true,
  });
  return { calls: () => calls };
}

function stubWindowTimer() {
  (globalThis as any).window ??= {};
  if (!(globalThis as any).window.setTimeout) (globalThis as any).window.setTimeout = () => 0;
  if (!(globalThis as any).window.clearTimeout) (globalThis as any).window.clearTimeout = () => {};
}

describe("workspace failure causes reach the screen", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    stubWindowTimer();
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a formatted-minutes failure keeps the server reason on the raw fallback and retry recovers", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "meeting-doc-fail",
      currentVariant: "main",
      docHtml: "",
      docFailed: false,
      docRaw: "",
      docError: "",
      mdHref: "#",
      transcriptTxtHref: "#",
      transcriptSrtHref: "#",
      currentVersion: null,
      currentMinutesRaw: "",
      versionIndex: null,
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        return Response.json({ ok: false, error: "회의록을 렌더하지 못했습니다." }, { status: 500 });
      }
      if (path.endsWith("/minutes")) {
        return Response.json({ ok: true, minutes: "# raw minutes", version: 3 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: "t" } });
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 3 });
      }
      return Response.json({ ok: true });
    });
    await ops.refreshDoc("current", "main");
    const failed = wsStore().get();
    assert.equal(failed.docFailed, true);
    assert.ok(failed.docRaw.length > 0);
    assert.match(failed.docError, /렌더하지 못했습니다/);
    assert.ok(failed.docErrorVersion != null);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      const path = u.pathname;
      if (path.endsWith("/minutes/html")) {
        return Response.json({ ok: true, html: "<p>v3 body</p>", version: 3 });
      }
      if (path.endsWith("/minutes")) {
        return Response.json({ ok: true, minutes: "# raw minutes", version: 3 });
      }
      if (path.endsWith("/minutes/versions")) {
        return Response.json({ ok: true, index: null, confirmed: null, auto_publish: false });
      }
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { title: "t" } });
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      if (path.endsWith("/hwpx/status")) return Response.json({ ok: true, renders: [] });
      if (path.endsWith("/wiki/status")) {
        return Response.json({ ok: true, request: null, overview: null, version: 3 });
      }
      return Response.json({ ok: true });
    });
    await ops.refreshDoc(failed.docErrorVersion ?? "current", failed.docErrorVariant || "main");
    const recovered = wsStore().get();
    assert.equal(recovered.docFailed, false);
    assert.equal(recovered.docError, "");
    assert.match(recovered.docHtml, /v3 body/);
  });

  it("a failed wiki-status refresh names the server reason next to the retry", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-w", currentVersion: 2 });
    mock.method(globalThis, "fetch", async () =>
      new Response(JSON.stringify({ ok: false, error: "위키 저장소 점검 중" }), { status: 500 }));
    await ops.refreshWikiStatus();
    const failed = wsStore().get();
    assert.equal(failed.wikiStatusError, true);
    assert.match(failed.wikiLine, /점검/);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async () =>
      Response.json({ version: 2, request: { request_id: "r1", status: "done", version: 2 } }));
    await ops.refreshWikiStatus();
    const recovered = wsStore().get();
    assert.equal(recovered.wikiStatusError, false);
    assert.doesNotMatch(recovered.wikiLine, /묻지 못했습니다/);
  });

  it("copy with no cached minutes explains instead of staying silent", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "synthetic-meeting",
      currentVersion: 2,
      docHtml: "<p>synthetic rendered minutes</p>",
      docFailed: false,
      docRaw: "",
      currentMinutesRaw: "",
    } as never);
    const clipboard = stubClipboard(async () => {});
    await ops.onCopy();
    const st = wsStore().get();
    assert.equal(clipboard.calls(), 0);
    assert.equal(st.copyFailed, true);
    assert.ok(st.copyMsg.length > 0);
  });

  it("a rejected minutes copy names the cause and points at manual copying", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "m-copy-1",
      currentMinutesRaw: "hello minutes",
      copied: false,
      copyFailed: false,
      copyMsg: "",
    });
    stubClipboard(async () => { throw new DOMException("Permission denied", "NotAllowedError"); });
    await ops.onCopy();
    const st = wsStore().get();
    assert.equal(st.copyFailed, true);
    assert.match(st.copyMsg, /Permission|denied|권한|거부/);
    assert.match(st.copyMsg, /직접/);
  });

  it("meeting-context sources name backend, configuration and missing-project causes apart", () => {
    const backend = contextSourceLabel({ status: "error", error_code: "unavailable" });
    const misconfigured = contextSourceLabel({ status: "error", error_code: "configuration_error" });
    const missing = contextSourceLabel({ status: "error", error_code: "project_missing" });
    assert.match(backend, /다시 시도/);
    assert.match(misconfigured, /관리자/);
    assert.match(missing, /관리자/);
    assert.notEqual(backend, misconfigured);
    assert.notEqual(backend, missing);
    assert.equal(contextSourceLabel({ status: "ok" }), "연결 확인");
    assert.equal(contextSourceLabel({ status: "disabled" }), "사용하지 않음");
  });
});
