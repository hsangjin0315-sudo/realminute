import assert from "node:assert/strict";
import test from "node:test";
import { createDwell, docCache, HOVER_DELAY_MS, prefetchSession } from "./prefetch.ts";
import type { Session } from "../../types.ts";

test("dwell handlers keep stable identities and cancel the pending prefetch", () => {
  const scheduled: Array<{ fn: () => void; ms: number }> = [];
  const cleared: unknown[] = [];
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (fn: () => void, ms: number) => {
        scheduled.push({ fn, ms });
        return scheduled.length;
      },
      clearTimeout: (id: unknown) => {
        cleared.push(id);
      },
    },
  });
  const row = (sid: string) => ({ session_id: sid }) as Session;
  const dwell = createDwell();
  assert.equal(dwell.start, dwell.start);
  assert.equal(dwell.stop, dwell.stop);
  dwell.start(row("s1"));
  assert.equal(scheduled.length, 1);
  assert.equal(scheduled[0].ms, HOVER_DELAY_MS);
  dwell.start(row("s2"));
  assert.deepEqual(cleared, [1]);
  assert.equal(scheduled.length, 2);
  dwell.stop();
  assert.deepEqual(cleared, [1, 2]);
  dwell.start(row("s3"));
  dwell.dispose();
  assert.deepEqual(cleared, [1, 2, 3]);
});

test("prefetched minutes retain the document issuer with the rendered version", async (t) => {
  const session = { session_id: "example-prefetched-issuer", minutes_current_version: 2 };
  t.mock.method(globalThis, "fetch", async (path: string) => Response.json(
    path.includes("/minutes/html")
      ? { ok: true, html: "<p>Example minutes</p>", version: 2, issuer: "Example Issuer" }
      : { ok: true, session },
  ));
  prefetchSession(session);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.deepEqual(docCache.take(session.session_id), {
    html: "<p>Example minutes</p>", version: 2, issuer: "Example Issuer",
  });
});
