import { afterEach, beforeEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

type Timer = { callback: () => void; delay: number };
let timers: Timer[] = [];

function installFakeWindow() {
  timers = [];
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (callback: () => void, delay: number) => {
        timers.push({ callback, delay });
        return timers.length;
      },
      clearTimeout: () => {},
      setInterval: () => 0,
      clearInterval: () => {},
    },
  });
}

function restoreWindow() {
  if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
  else Reflect.deleteProperty(globalThis, "window");
}

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i++) await new Promise<void>((resolve) => setImmediate(resolve));
};

async function tick(delay: number) {
  const index = timers.findIndex((t) => t.delay === delay);
  assert.ok(index >= 0, `expected a ${delay}ms poll timer (got [${timers.map((t) => t.delay)}])`);
  const [timer] = timers.splice(index, 1);
  timer.callback();
  await flush();
}

beforeEach(() => {
  wsStore().set(structuredClone(initial));
  installFakeWindow();
});

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  timers = [];
  restoreWindow();
});

test("wiki progress polling survives a transient status failure and resumes on recovery", async () => {
  wsStore().set({
    sid: "wiki-446",
    currentVersion: 7,
    wikiBtnDisabled: false,
    wikiLine: "",
    wikiStatusError: false,
  });
  let statusReads = 0;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    const path = u.pathname;
    if (path.endsWith("/wiki/request")) {
      assert.equal(init?.method ?? "GET", "POST");
      return Response.json({ ok: true, request: { request_id: "r1", status: "pending" } });
    }
    if (path.endsWith("/wiki/status")) {
      statusReads += 1;
      if (statusReads === 1 || statusReads === 2) {
        return Response.json({
          ok: true,
          request: { request_id: "r1", status: "pending", version: 7 },
          overview: null,
          queue: { position: 2, lane: "publish" },
          version: 7,
        });
      }
      if (statusReads === 3) {
        return Response.json({ ok: false, error: "boom" }, { status: 500 });
      }
      return Response.json({
        ok: true,
        request: { request_id: "r1", status: "done", version: 7, wiki_url: "https://example.com/wiki/x" },
        overview: null,
        queue: null,
        version: 7,
      });
    }
    if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });

  const ops = wsOp();
  await ops.onWikiReflect();
  await flush();
  assert.match(wsStore().get().wikiLine, /대기/);

  await tick(3000); // poll iteration 1: still pending
  assert.match(wsStore().get().wikiLine, /대기/);
  assert.equal(wsStore().get().wikiStatusError, false);

  await tick(3000); // poll iteration 2: transient 500 — must surface the cause and keep polling
  assert.match(wsStore().get().wikiLine, /묻지 못했습니다/);
  assert.equal(wsStore().get().wikiStatusError, true);
  assert.ok(timers.some((t) => t.delay === 3000), "poll must schedule another round after a failed read");

  await tick(3000); // poll iteration 3: server recovered, request done
  await flush();
  assert.match(wsStore().get().wikiLine, /위키 반영 완료/);
  assert.equal(wsStore().get().wikiStatusError, false);
});
