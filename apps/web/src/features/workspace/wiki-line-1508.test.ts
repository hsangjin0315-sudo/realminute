import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wikiNotice, wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function stubWindowTimer() {
  (globalThis as any).window ??= {};
  if (!(globalThis as any).window.setTimeout) (globalThis as any).window.setTimeout = () => 0;
  if (!(globalThis as any).window.clearTimeout) (globalThis as any).window.clearTimeout = () => {};
  if (!(globalThis as any).window.setInterval) (globalThis as any).window.setInterval = () => 0;
  if (!(globalThis as any).window.clearInterval) (globalThis as any).window.clearInterval = () => {};
}

describe("wiki failure line reaches the screen with a retry", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    stubWindowTimer();
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("maps an empty line to no notice and a plain line to status without retry", () => {
    assert.equal(wikiNotice({ wikiLine: "", wikiStatusError: false, wikiErrorRetry: null }), null);
    const info = wikiNotice({ wikiLine: "위키에 반영하는 중입니다.", wikiStatusError: false, wikiErrorRetry: null });
    assert.equal(info?.line, "위키에 반영하는 중입니다.");
    assert.equal(info?.retry, null);
    assert.equal(info?.alert, false);
  });

  it("maps each stored failure to its retry target", () => {
    const status = wikiNotice({ wikiLine: "위키 반영 상태를 묻지 못했습니다: synthetic", wikiStatusError: true, wikiErrorRetry: "status" });
    assert.equal(status?.retry, "status");
    assert.equal(status?.alert, true);
    const approve = wikiNotice({ wikiLine: "승인하지 못했습니다: synthetic", wikiStatusError: false, wikiErrorRetry: "approve" });
    assert.equal(approve?.retry, "approve");
    assert.equal(approve?.alert, true);
    const reflect = wikiNotice({ wikiLine: "등재 이어하기 실패: synthetic", wikiStatusError: false, wikiErrorRetry: "reflect" });
    assert.equal(reflect?.retry, "reflect");
    assert.equal(reflect?.alert, true);
    const request = wikiNotice({ wikiLine: "위키 반영 요청 실패: synthetic", wikiStatusError: false, wikiErrorRetry: "reflect" });
    assert.equal(request?.retry, "reflect");
    assert.equal(request?.alert, true);
  });

  it("a failed status read keeps the server cause with a status retry and the retry clears it", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "synthetic-wiki-status", currentVersion: 2 });
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ ok: false, error: "synthetic wiki outage" }), { status: 500 }));
    await ops.refreshWikiStatus();
    const failed = wsStore().get();
    assert.equal(failed.wikiStatusError, true);
    assert.equal(failed.wikiErrorRetry, "status");
    assert.match(failed.wikiLine, /synthetic wiki outage/);
    const notice = wikiNotice(failed);
    assert.equal(notice?.retry, "status");
    assert.equal(notice?.alert, true);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async () => Response.json({ version: 2, request: { request_id: "r1", status: "done", version: 2 } }));
    await ops.refreshWikiStatus();
    const recovered = wsStore().get();
    assert.equal(recovered.wikiStatusError, false);
    assert.equal(recovered.wikiErrorRetry, null);
    assert.doesNotMatch(recovered.wikiLine, /synthetic wiki outage/);
  });

  it("a rejected approval keeps the server cause with an approve retry", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "synthetic-wiki-approve",
      currentVersion: 3,
      wikiRequestId: "req-approve",
      wikiApproveQs: [],
      wikiDrafts: {},
      wikiLine: "",
      wikiErrorRetry: null,
      wikiBusy: false,
    } as never);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/wiki/approve")) {
        return new Response(JSON.stringify({ ok: false, error: "synthetic approve outage" }), { status: 500 });
      }
      return Response.json({ ok: true });
    });
    await ops.onWikiApprove();
    const failed = wsStore().get();
    assert.match(failed.wikiLine, /승인하지 못했습니다/);
    assert.match(failed.wikiLine, /synthetic approve outage/);
    assert.equal(failed.wikiErrorRetry, "approve");
    assert.equal(wikiNotice(failed)?.retry, "approve");
  });

  it("a rejected resume keeps the server cause with a reflect retry", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "synthetic-wiki-resume",
      currentVersion: 4,
      wikiLine: "",
      wikiErrorRetry: null,
      wikiBtnDisabled: false,
      recovery: { phase: "ingest_stalled", action: "wiki_resume", request_id: "req-resume" },
    } as never);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/wiki/resume")) {
        return new Response(JSON.stringify({ ok: false, error: "synthetic resume outage" }), { status: 500 });
      }
      return Response.json({ ok: true });
    });
    await ops.onWikiReflect();
    const failed = wsStore().get();
    assert.match(failed.wikiLine, /등재 이어하기 실패/);
    assert.match(failed.wikiLine, /synthetic resume outage/);
    assert.equal(failed.wikiErrorRetry, "reflect");
    assert.equal(wikiNotice(failed)?.retry, "reflect");
  });

  it("a rejected reflect request keeps the server cause with a reflect retry and the retry clears it", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "synthetic-wiki-request",
      currentVersion: 5,
      wikiLine: "",
      wikiErrorRetry: null,
      wikiBtnDisabled: false,
      recovery: null,
      wikiApprovable: false,
      wikiRequestId: null,
    } as never);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/wiki/request")) {
        return new Response(JSON.stringify({ ok: false, error: "synthetic request outage" }), { status: 500 });
      }
      return Response.json({ ok: true });
    });
    await ops.onWikiReflect();
    const failed = wsStore().get();
    assert.match(failed.wikiLine, /위키 반영 요청 실패/);
    assert.match(failed.wikiLine, /synthetic request outage/);
    assert.equal(failed.wikiErrorRetry, "reflect");
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/wiki/request")) {
        return Response.json({ ok: true, request: { request_id: "req-new", status: "pending" } });
      }
      if (u.pathname.endsWith("/wiki/status")) {
        return Response.json({ ok: true, version: 5, request: { request_id: "req-new", status: "pending" } });
      }
      if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    await ops.onWikiReflect();
    const recovered = wsStore().get();
    assert.equal(recovered.wikiErrorRetry, null);
    assert.doesNotMatch(recovered.wikiLine, /synthetic request outage/);
  });
});
