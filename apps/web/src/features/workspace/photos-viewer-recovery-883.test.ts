import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import * as React from "react";
import { settleViewerDelete, usePhotos, viewerDeleteMessage } from "./photos.ts";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function renderPhotos(initialSid: string, onChanged?: () => void) {
  type Effect = { deps?: readonly unknown[]; cleanup?: () => void };
  const slots: unknown[] = [];
  const effects: Effect[] = [];
  const internals = (React as unknown as {
    __CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE: { H: unknown };
  }).__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
  let sid: string | null | undefined = initialSid;
  let value!: ReturnType<typeof usePhotos>;
  let dirty = false;

  function render(...next: [sid?: string | null]) {
    if (next.length) sid = next[0];
    do {
      dirty = false;
      let cursor = 0;
      const pending: (() => void)[] = [];
      const previous = internals.H;
      internals.H = {
        useState<T>(initial: T | (() => T)) {
          const index = cursor++;
          if (!(index in slots)) slots[index] = typeof initial === "function" ? (initial as () => T)() : initial;
          return [slots[index], (next: T | ((current: T) => T)) => {
            const result = typeof next === "function" ? (next as (current: T) => T)(slots[index] as T) : next;
            if (!Object.is(slots[index], result)) { slots[index] = result; dirty = true; }
          }];
        },
        useRef<T>(initial: T) {
          const index = cursor++;
          if (!(index in slots)) slots[index] = { current: initial };
          return slots[index];
        },
        useEffect(create: () => void | (() => void), deps?: readonly unknown[]) {
          const index = cursor++;
          const old = effects[index];
          if (old && deps && old.deps && deps.length === old.deps!.length && deps.every((dep, i) => Object.is(dep, old.deps![i]))) return;
          pending.push(() => {
            old?.cleanup?.();
            effects[index] = { deps, cleanup: create() || undefined };
          });
        },
      };
      try { value = usePhotos(sid, onChanged); }
      finally { internals.H = previous; }
      for (const effect of pending) effect();
    } while (dirty);
  }

  render();
  return {
    get value() { return value; },
    render,
    async flush() {
      await new Promise<void>((resolve) => setImmediate(resolve));
      render();
    },
    unmount() { for (const effect of effects) effect?.cleanup?.(); },
  };
}

function fixture(t: TestContext) {
  const reads: { url: string; response: ReturnType<typeof deferred<Response>> }[] = [];
  const writes: { url: string; response: ReturnType<typeof deferred<Response>> }[] = [];
  t.mock.method(globalThis, "fetch", (url: string, init?: RequestInit) => {
    const response = deferred<Response>();
    (init?.method === "POST" ? writes : reads).push({ url: String(url), response });
    return response.promise;
  });
  const onChanged = t.mock.fn();
  const hook = renderPhotos("demo-photo-viewer-883", onChanged);
  t.after(() => hook.unmount());
  return { hook, reads, writes };
}

test("a failed delete keeps its photo while recovery is pending and when it fails", async (t) => {
  const { hook, reads, writes } = fixture(t);
  reads[0].response.resolve(Response.json({ ok: true, photos: ["a.jpg", "b.jpg"] }));
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["a.jpg", "b.jpg"]);
  const viewerOpen = 1;
  const pending = hook.value.remove("b.jpg");
  hook.render();
  assert.equal(hook.value.busy, true);
  assert.equal(writes.length, 1);
  writes[0].response.resolve(Response.json({ ok: false, error: "network loss" }, { status: 409 }));
  assert.equal(await pending, false);
  hook.render();
  assert.equal(reads.length, 2);
  assert.deepEqual(hook.value.photos, ["a.jpg", "b.jpg"]);
  assert.equal(hook.value.busy, false);
  assert.equal(hook.value.status, "network loss");
  assert.ok(viewerOpen < hook.value.photos.length);
  assert.equal(viewerDeleteMessage("b.jpg", hook.value.photos[viewerOpen], hook.value.status), "network loss");
  reads[1].response.resolve(Response.json({ ok: false, error: "network loss" }, { status: 500 }));
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["a.jpg", "b.jpg"]);
  assert.ok(viewerOpen < hook.value.photos.length);
  assert.ok(viewerDeleteMessage("b.jpg", hook.value.photos[viewerOpen], hook.value.status).length > 0);
});

test("a delete that succeeds after the viewer closed leaves it closed", async (t) => {
  const { hook, reads, writes } = fixture(t);
  reads[0].response.resolve(Response.json({ ok: true, photos: ["a.jpg", "b.jpg"] }));
  await hook.flush();
  const countAtStart = hook.value.photos.length;
  const pending = hook.value.remove("a.jpg");
  hook.render();
  assert.equal(writes.length, 1);
  const closed: number | null = null;
  writes[0].response.resolve(Response.json({ ok: true, photos: ["b.jpg"] }));
  assert.equal(await pending, true);
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["b.jpg"]);
  assert.equal(
    settleViewerDelete({ ok: true, cause: "", name: "a.jpg", count: countAtStart, index: closed }).closeTo,
    null,
  );
});

test("a delete that succeeds after navigation settles from the current photo", async (t) => {
  const { hook, reads, writes } = fixture(t);
  reads[0].response.resolve(Response.json({ ok: true, photos: ["a.jpg", "b.jpg"] }));
  await hook.flush();
  const countAtStart = hook.value.photos.length;
  const pending = hook.value.remove("a.jpg");
  hook.render();
  assert.equal(writes.length, 1);
  writes[0].response.resolve(Response.json({ ok: true, photos: ["b.jpg"] }));
  assert.equal(await pending, true);
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["b.jpg"]);
  assert.equal(
    settleViewerDelete({ ok: true, cause: "", name: "a.jpg", count: countAtStart, index: 1 }).closeTo,
    0,
  );
});
