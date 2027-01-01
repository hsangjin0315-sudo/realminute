import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { copyButtonLabel, wsOp, wsStore } from "./workspace-store.ts";
import { missingContextSources } from "./context-label.ts";

const initial = structuredClone(wsStore().get());

function stubClipboard(impl: (text: string) => Promise<void>): void {
  Object.defineProperty(globalThis, "navigator", {
    value: { clipboard: { writeText: async (text: string) => { await impl(text); } } },
    configurable: true,
    writable: true,
  });
}

function stubWindowTimer(): void {
  (globalThis as any).window ??= {};
  if (!(globalThis as any).window.setTimeout) (globalThis as any).window.setTimeout = () => 0;
  if (!(globalThis as any).window.clearTimeout) (globalThis as any).window.clearTimeout = () => {};
}

function sessionWith(sources: Record<string, { status: string; error_code?: string }>) {
  return Response.json({
    ok: true,
    session: {
      review_stage: "review_pending",
      context_status: { at: "t2", job_id: "job-2", sources },
    },
  });
}

describe("toolbar copy and source recovery", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    stubWindowTimer();
  });
  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a denied clipboard maps to a retry label and an announced message", async () => {
    wsStore().set({
      currentMinutesRaw: "synthetic minutes",
      copied: false,
      copyFailed: false,
      copyMsg: "",
    } as never);
    stubClipboard(async () => { throw new DOMException("Permission denied", "NotAllowedError"); });
    await wsOp().onCopy();
    const st = wsStore().get();
    assert.equal(st.copyFailed, true);
    assert.ok(st.copyMsg.length > 0);
    assert.equal(copyButtonLabel(st), "복사 실패 · 다시 시도");
  });

  it("an unavailable clipboard API keeps the copy label and explains", async () => {
    wsStore().set({
      currentMinutesRaw: "synthetic minutes",
      copied: false,
      copyFailed: false,
      copyMsg: "",
    } as never);
    Object.defineProperty(globalThis, "navigator", {
      value: {},
      configurable: true,
      writable: true,
    });
    await wsOp().onCopy();
    const st = wsStore().get();
    assert.equal(st.copyFailed, false);
    assert.match(st.copyMsg, /브라우저/);
    assert.equal(copyButtonLabel(st), "회의록 복사");
  });

  it("a successful copy flashes the copied label with no message", async () => {
    wsStore().set({
      currentMinutesRaw: "synthetic minutes",
      copied: false,
      copyFailed: true,
      copyMsg: "stale",
    } as never);
    stubClipboard(async () => {});
    await wsOp().onCopy();
    const st = wsStore().get();
    assert.equal(st.copied, true);
    assert.equal(st.copyMsg, "");
    assert.equal(copyButtonLabel(st), "복사됨");
  });

  it("a recovered source snapshot clears the missing-source box", async () => {
    wsStore().set({
      sid: "synthetic-recovered",
      contextStatus: {
        at: "t1",
        job_id: "job-1",
        sources: { projects: { status: "error", error_code: "project_missing" } },
      },
    } as never);
    assert.equal(missingContextSources(wsStore().get().contextStatus).length, 1);
    mock.method(globalThis, "fetch", async () => sessionWith({
      projects: { status: "ok" },
      search: { status: "ok" },
    }));
    await wsOp().refreshInputMode();
    assert.deepEqual(missingContextSources(wsStore().get().contextStatus), []);
  });

  it("a still-failing snapshot keeps the missing-source box", async () => {
    wsStore().set({
      sid: "synthetic-still-failing",
      contextStatus: {
        at: "t1",
        job_id: "job-1",
        sources: { projects: { status: "error", error_code: "project_missing" } },
      },
    } as never);
    mock.method(globalThis, "fetch", async () => sessionWith({
      projects: { status: "error", error_code: "project_missing" },
      search: { status: "ok" },
    }));
    await wsOp().refreshInputMode();
    const missing = missingContextSources(wsStore().get().contextStatus);
    assert.equal(missing.length, 1);
    assert.equal(missing[0].key, "projects");
  });
});
