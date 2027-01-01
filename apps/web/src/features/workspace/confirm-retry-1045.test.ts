import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i++) await new Promise<void>((resolve) => setImmediate(resolve));
};

describe("confirm-preview failure names the next step and retries", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    Object.defineProperty(globalThis, "window", {
      configurable: true,
      value: {
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
      },
    });
  });

  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
    if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
    else Reflect.deleteProperty(globalThis, "window");
  });

  it("a same-meeting confirm failure keeps the cause, names the next step and retries", async () => {
    wsStore().set({ sid: "confirm-retry-1", currentVersion: 3 } as never);
    assert.equal(wsStore().get().confirmFailed, false);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/minutes/confirm")) {
        return Response.json({ ok: false, error: "DB 읽기 실패" }, { status: 500 });
      }
      return Response.json({ ok: true });
    });
    await wsOp().onConfirmOpen();
    await flush();
    const failed = wsStore().get();
    assert.equal(failed.wikiOpen, false);
    assert.match(failed.confirmLine, /DB 읽기 실패/);
    assert.match(failed.confirmLine, /다시/);
    assert.equal(failed.confirmFailed, true);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/minutes/confirm")) {
        return Response.json({ ok: true, preview: { version: 3 }, needs_confirm: [], auto_publish: false, sha256: "sha-1" });
      }
      return Response.json({ ok: true });
    });
    await wsOp().onConfirmOpen();
    await flush();
    const recovered = wsStore().get();
    assert.equal(recovered.wikiOpen, true);
    assert.equal(recovered.confirmFailed, false);
    assert.equal(recovered.confirmLine, "");
  });

  it("a delayed confirm-open failure leaves the newly opened meeting alone", async () => {
    wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
    let release!: (value: Response) => void;
    let started!: () => void;
    const gate = new Promise<Response>((resolve) => { release = resolve; });
    const startedP = new Promise<void>((resolve) => { started = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/minutes/confirm")) {
        started();
        return gate;
      }
      return Response.json({ ok: true });
    });
    const pending = wsOp().onConfirmOpen();
    await startedP;
    wsStore().set({ sid: "meeting-b", currentVersion: 3, confirmLine: "B-line", confirmFailed: false } as never);
    release(new Response(JSON.stringify({ ok: false, error: "A open boom" }), { status: 500 }));
    await pending;
    await flush();
    const cur = wsStore().get();
    assert.equal(cur.sid, "meeting-b");
    assert.equal(cur.confirmLine, "B-line");
    assert.equal(cur.confirmFailed, false);
    assert.doesNotMatch(cur.confirmLine, /A open boom/);
  });
});
