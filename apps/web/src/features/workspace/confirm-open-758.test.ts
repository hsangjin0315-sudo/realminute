import { afterEach, beforeEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i++) await new Promise<void>((resolve) => setImmediate(resolve));
};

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

function gateResponse() {
  let release!: (value: Response) => void;
  let started!: () => void;
  const gate = new Promise<Response>((resolve) => { release = resolve; });
  const startedP = new Promise<void>((resolve) => { started = resolve; });
  return { gate, release, startedP, started: () => started() };
}

test("a delayed confirm-open success keeps B's dialog and confirmation line", async () => {
  const ops = wsOp();
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  const openGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
      if (body.session_id === "meeting-a") {
        openGate.started();
        return openGate.gate;
      }
    }
    return Response.json({ ok: true });
  });
  const pending = ops.onConfirmOpen();
  await openGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 3, confirmLine: "B-confirm-758" } as never);
  ops.openWikiDialog({ version: 3, title: "B preview" }, [{ label: "B-need-758" }], "confirm", "sha-b");
  assert.equal(wsStore().get().wikiOpen, true);
  openGate.release(Response.json({
    ok: true,
    preview: { version: 7, title: "A preview" },
    needs_confirm: [],
    auto_publish: true,
    sha256: "sha-a",
  }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(cur.wikiOpen, true);
  assert.deepEqual(cur.wikiNeeds, [{ label: "B-need-758" }]);
  assert.equal((cur.wikiPreview as { title?: string }).title, "B preview");
  assert.equal(cur.confirmLine, "B-confirm-758");
});

test("a delayed confirm-open failure keeps B's confirmation line", async () => {
  const ops = wsOp();
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  const openGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      openGate.started();
      return openGate.gate;
    }
    return Response.json({ ok: true });
  });
  const pending = ops.onConfirmOpen();
  await openGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 3, confirmLine: "B-confirm-758" } as never);
  ops.openWikiDialog({ version: 3, title: "B preview" }, [{ label: "B-need-758" }], "confirm", "sha-b");
  openGate.release(new Response(JSON.stringify({ ok: false, error: "A open boom-758" }), { status: 500 }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(cur.confirmLine, "B-confirm-758");
  assert.deepEqual(cur.wikiNeeds, [{ label: "B-need-758" }]);
  assert.doesNotMatch(cur.confirmLine, /A open boom-758/);
});

test("a same-meeting confirm-open still opens its own dialog", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  const ops = wsOp();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      return Response.json({
        ok: true,
        preview: { version: 7, title: "A preview" },
        needs_confirm: [],
        auto_publish: false,
        sha256: "sha-a",
      });
    }
    return Response.json({ ok: true });
  });
  await ops.onConfirmOpen();
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.wikiOpen, true);
  assert.equal((cur.wikiPreview as { title?: string }).title, "A preview");
  assert.equal(cur.confirmLine, "");
});
