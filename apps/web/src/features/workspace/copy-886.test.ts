import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { FALLBACK_QUESTION_TEXT, roleName, wikiLineFor, wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

function stubWindowTimer() {
  (globalThis as any).window ??= {};
  if (!(globalThis as any).window.setTimeout) (globalThis as any).window.setTimeout = () => 0;
  if (!(globalThis as any).window.clearTimeout) (globalThis as any).window.clearTimeout = () => {};
}

describe("wording bundle 886: workspace names no ids or pipeline terms", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    stubWindowTimer();
    (reg as any).wsPast = { reveal() {} };
    (reg as any).flow = { adoptJob() {} };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    } });
  });

  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
    Reflect.deleteProperty(globalThis, "localStorage");
    delete (reg as any).wsPast;
    delete (reg as any).flow;
  });

  it("falls back to a plain wiki line without the raw status code", () => {
    assert.equal(wikiLineFor({ status: "mystery_xyz" }, null, 1), "위키 반영 상태를 확인하고 있습니다.");
    assert.doesNotMatch(wikiLineFor({ status: "mystery_xyz" }, null, 1), /mystery_xyz/);
  });

  it("names the chat speaker without the pipeline word", () => {
    assert.equal(roleName("agent"), "회의록 도우미");
    assert.equal(roleName("user"), "나");
    assert.equal(roleName("system"), "시스템");
  });

  it("falls back to a plain question without the raw item id", () => {
    assert.equal(FALLBACK_QUESTION_TEXT, "확인해 주세요");
    assert.doesNotMatch(FALLBACK_QUESTION_TEXT, /[0-9]/);
  });

  it("describes the wiki resume button without pipeline terms", async () => {
    wsStore().set({ sid: "demo-wiki", currentVersion: 2 });
    mock.method(globalThis, "fetch", async (url: string) =>
      Response.json(url.includes("/recovery/status") ? { ok: true, action: "wiki_resume" } : { ok: true }));
    await wsOp().refreshRecoveryStatus();
    assert.equal(wsStore().get().wikiBtnLabel, "반영 이어하기");
    assert.equal(wsStore().get().wikiBtnTitle, "멈춘 곳부터 반영을 이어합니다.");
    assert.doesNotMatch(wsStore().get().wikiBtnTitle, /판본|미완료|재시도/);
  });

  it("describes the operator wait without an id handoff", async () => {
    wsStore().set({ sid: "demo-wiki", currentVersion: 2 });
    mock.method(globalThis, "fetch", async (url: string) =>
      Response.json(url.includes("/recovery/status") ? { ok: true, action: "ops" } : { ok: true }));
    await wsOp().refreshRecoveryStatus();
    assert.equal(wsStore().get().wikiBtnTitle, "운영자 확인을 기다리는 중입니다. 확인이 끝나면 반영이 이어집니다.");
    assert.doesNotMatch(wsStore().get().wikiBtnTitle, /식별자|전달하세요/);
  });

  it("accepts the resume and lands on a plain in-progress line", async () => {
    wsStore().set({ sid: "demo-wiki", currentVersion: 2, recovery: { action: "wiki_resume", request_id: "r1" } as never });
    let releaseStatus!: () => void;
    const statusGate = new Promise<Response>((resolve) => {
      releaseStatus = () => resolve(Response.json({ ok: true, request: { status: "running", version: 2 }, overview: null, version: 2 }));
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/wiki/resume")) return Response.json({ ok: true, request: {} });
      if (path.endsWith("/wiki/status")) return statusGate;
      return Response.json({ ok: true });
    });
    const pending = wsOp().onWikiReflect();
    let seen = "";
    for (let i = 0; i < 200 && seen !== "반영을 이어합니다."; i++) {
      await new Promise((r) => setTimeout(r, 0));
      seen = wsStore().get().wikiLine;
    }
    assert.equal(seen, "반영을 이어합니다.");
    releaseStatus();
    await pending;
    assert.equal(wsStore().get().wikiLine, "위키에 반영하는 중입니다.");
    assert.doesNotMatch(wsStore().get().wikiLine, /등재|미완료|단계/);
  });

  it("points at the screen, not the internal dock name", async () => {
    wsStore().set({ sid: "demo-wiki", currentVersion: 2, transcriptCheck: true });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) return Response.json({ ok: true, session: {} });
      if (path.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "demo-job" });
      return Response.json({ ok: true });
    });
    await wsOp().onTranscriptDecision({});
    assert.equal(wsStore().get().recoveryLine, "요청을 접수했습니다. 진행 상황은 화면 아래에서 확인하세요.");
  });
});
