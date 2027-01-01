import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import * as React from "react";
import { usePhotos } from "./photos.ts";
import { startLive } from "../../lib/live.ts";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

// Run the real hook and its dependency-based effects without a DOM dependency.
// State updates are batched until render(); every replaced effect is cleaned up.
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
  let stateUpdates = 0;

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
            stateUpdates += 1;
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
          if (old && deps && old.deps && deps.length === old.deps.length && deps.every((dep, i) => Object.is(dep, old.deps![i]))) return;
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
    get stateUpdates() { return stateUpdates; },
    render,
    async flush() {
      // Drain the resolved HTTP/JSON promise chain, without a timed sleep.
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
  const hook = renderPhotos("demo-photo-recovery-602", onChanged);
  t.after(() => hook.unmount());
  return { hook, reads, writes, onChanged };
}

for (const action of ["upload", "delete"] as const) {
  test(`a rejected ${action} keeps its explanation through the recovery effect and GET`, async (t) => {
    const { hook, reads, writes } = fixture(t);
    assert.equal(reads.length, 1, "the initial list is still pending");
    const pending = action === "upload"
      ? hook.value.upload([new File(["synthetic photo"], "blocked.jpg", { type: "image/jpeg" })])
      : hook.value.remove("blocked.jpg");
    hook.render();
    assert.equal(hook.value.busy, true);
    if (action === "upload") assert.match(hook.value.status, /올리는 중/);
    assert.equal(writes.length, 1);
    assert.match(writes[0].url, action === "upload" ? /\/photo\?/ : /\/photo\/delete$/);
    const reason = `synthetic ${action} rejection`;
    writes[0].response.resolve(Response.json({ ok: false, error: reason }, { status: 409 }));
    const result = await pending;
    if (action === "delete") assert.equal(result, false);
    hook.render();

    const expected = action === "upload" ? `blocked.jpg: ${reason}` : reason;
    assert.equal(reads.length, 2, "the real reload effect must start a recovery GET");
    assert.equal(hook.value.status, expected, "recovery must not erase the failure before its GET finishes");
    assert.equal(hook.value.busy, false);
    assert.equal(hook.value.loadError, false);

    reads[0].response.resolve(Response.json({ ok: true, photos: ["obsolete.jpg"] }));
    await hook.flush();
    assert.deepEqual(hook.value.photos, [], "the invalidated initial read must remain ignored");
    assert.equal(hook.value.status, expected);
    reads[1].response.resolve(Response.json({ ok: true, photos: ["existing.jpg"] }));
    await hook.flush();
    assert.deepEqual(hook.value.photos, ["existing.jpg"], "the recovery GET must restore the authoritative list");
    assert.equal(hook.value.status, expected, "successful recovery must leave the failed operation explained");
    assert.equal(hook.value.loadError, false);

    hook.value.reload();
    hook.render();
    assert.equal(hook.value.status, "", "an explicit user reload still clears the old explanation");
    assert.equal(reads.length, 3);
    reads[2].response.resolve(Response.json({ ok: true, photos: ["existing.jpg"] }));
    await hook.flush();
    assert.equal(hook.value.status, "");
  });
}

test("changing meetings clears a mutation failure and ignores the old recovery GET", async (t) => {
  const { hook, reads, writes } = fixture(t);
  const pending = hook.value.remove("blocked.jpg");
  writes[0].response.resolve(Response.json({ ok: false, error: "synthetic delete rejection" }, { status: 409 }));
  assert.equal(await pending, false);
  hook.render();
  assert.equal(hook.value.status, "synthetic delete rejection");
  assert.equal(reads.length, 2);

  hook.render("demo-other-602");
  assert.equal(hook.value.status, "", "the failure belongs to the previous meeting");
  assert.equal(reads.length, 3);
  assert.match(reads[2].url, /session_id=demo-other-602/);
  reads[2].response.resolve(Response.json({ ok: true, photos: ["other.jpg"] }));
  await hook.flush();
  reads[0].response.resolve(Response.json({ ok: true, photos: ["obsolete.jpg"] }));
  reads[1].response.resolve(Response.json({ ok: false, error: "synthetic old recovery failure" }, { status: 409 }));
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["other.jpg"]);
  assert.equal(hook.value.status, "");
  assert.equal(hook.value.loadError, false);
});

test("an explicit list retry clears its load error and can recover successfully", async (t) => {
  const { hook, reads } = fixture(t);
  reads[0].response.resolve(Response.json({ ok: false, error: "synthetic list failure" }, { status: 409 }));
  await hook.flush();
  assert.equal(hook.value.status, "synthetic list failure");
  assert.equal(hook.value.loadError, true);

  hook.value.reload();
  hook.render();
  assert.equal(hook.value.status, "");
  assert.equal(hook.value.loadError, false);
  assert.equal(reads.length, 2);
  reads[1].response.resolve(Response.json({ ok: true, photos: ["recovered.jpg"] }));
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["recovered.jpg"]);
  assert.equal(hook.value.status, "");
  assert.equal(hook.value.loadError, false);
});

function startMutation(hook: ReturnType<typeof renderPhotos>, action: "upload" | "delete", name = "obsolete.jpg") {
  return action === "upload"
    ? hook.value.upload([new File(["synthetic photo"], name, { type: "image/jpeg" })])
    : hook.value.remove(name);
}

for (const action of ["upload", "delete"] as const) {
  for (const away of ["demo-other-602", null, undefined]) {
    for (const rejected of [false, true]) {
      test(`an old ${action} ${rejected ? "rejection" : "success"} is ignored after A-to-${away}-to-A`, async (t) => {
        const { hook, reads, writes, onChanged } = fixture(t);
        const pending = startMutation(hook, action);
        hook.render();
        assert.equal(hook.value.busy, true);

        hook.render(away);
        assert.equal(hook.value.busy, false, "leaving a binding must release its busy state");
        assert.equal(hook.value.status, "");
        hook.render("demo-photo-recovery-602");
        assert.equal(hook.value.busy, false);
        const readCount = away ? 3 : 2;
        assert.equal(reads.length, readCount);
        assert.match(reads.at(-1)!.url, /session_id=demo-photo-recovery-602/);
        reads.at(-1)!.response.resolve(Response.json({ ok: true, photos: ["authoritative.jpg"] }));
        await hook.flush();
        assert.deepEqual(hook.value.photos, ["authoritative.jpg"]);
        assert.equal(hook.value.status, "");
        assert.equal(hook.value.loadError, false);

        // No live event or newer mutation may mask the missing lifetime guard.
        const updates = hook.stateUpdates;
        writes[0].response.resolve(rejected
          ? Response.json({ ok: false, error: "synthetic old mutation rejection" }, { status: 409 })
          : Response.json({ ok: true, photos: ["obsolete.jpg"] }));
        const result = await pending;
        if (action === "delete") assert.equal(result, false, "the old visit must not report a successful deletion");
        await hook.flush();
        assert.deepEqual(hook.value.photos, ["authoritative.jpg"]);
        assert.equal(hook.value.status, "");
        assert.equal(hook.value.loadError, false);
        assert.equal(hook.value.busy, false);
        assert.equal(hook.stateUpdates, updates, "the old completion must not update any state");
        assert.equal(reads.length, readCount, "the old failure must not schedule recovery in the returned visit");
        assert.equal(onChanged.mock.callCount(), 0, "the old visit must not notify the current screen");

        const fresh = startMutation(hook, action, action === "upload" ? "fresh.jpg" : "authoritative.jpg");
        hook.render();
        assert.equal(hook.value.busy, true, "a returned binding must still accept mutations");
        const finalPhotos = action === "upload" ? ["authoritative.jpg", "fresh.jpg"] : [];
        writes[1].response.resolve(Response.json({ ok: true, photos: finalPhotos }));
        const freshResult = await fresh;
        if (action === "delete") assert.equal(freshResult, true);
        await hook.flush();
        assert.deepEqual(hook.value.photos, finalPhotos);
        assert.equal(hook.value.status, "");
        assert.equal(hook.value.loadError, false);
        assert.equal(hook.value.busy, false);
        assert.equal(reads.length, readCount);
        assert.equal(onChanged.mock.callCount(), 1, "only the new visit's mutation should notify");
      });
    }
  }

  for (const rejected of [false, true]) {
    test(`an old ${action} ${rejected ? "rejection" : "success"} cannot clear a new visit's busy upload`, async (t) => {
      const { hook, reads, writes, onChanged } = fixture(t);
      const pending = startMutation(hook, action);
      hook.render();
      hook.render("demo-other-602");
      hook.render("demo-photo-recovery-602");
      reads[2].response.resolve(Response.json({ ok: true, photos: ["authoritative.jpg"] }));
      await hook.flush();

      const fresh = startMutation(hook, "upload", "fresh.jpg");
      hook.render();
      assert.equal(hook.value.busy, true);
      assert.match(hook.value.status, /올리는 중/);
      const status = hook.value.status;
      const updates = hook.stateUpdates;
      writes[0].response.resolve(rejected
        ? Response.json({ ok: false, error: "synthetic old mutation rejection" }, { status: 409 })
        : Response.json({ ok: true, photos: ["obsolete.jpg"] }));
      const result = await pending;
      if (action === "delete") assert.equal(result, false);
      await hook.flush();
      assert.equal(hook.value.busy, true, "the new upload owns the busy state");
      assert.equal(hook.value.status, status, "the new upload owns its progress message");
      assert.deepEqual(hook.value.photos, ["authoritative.jpg"]);
      assert.equal(hook.value.loadError, false);
      assert.equal(hook.stateUpdates, updates);
      assert.equal(reads.length, 3);
      assert.equal(onChanged.mock.callCount(), 0);

      writes[1].response.resolve(Response.json({ ok: true, photos: ["authoritative.jpg", "fresh.jpg"] }));
      await fresh;
      await hook.flush();
      assert.deepEqual(hook.value.photos, ["authoritative.jpg", "fresh.jpg"]);
      assert.equal(hook.value.busy, false);
      assert.equal(hook.value.status, "");
      assert.equal(hook.value.loadError, false);
      assert.equal(onChanged.mock.callCount(), 1);
    });

    test(`an old ${action} ${rejected ? "rejection" : "success"} preserves the returned visit's list error`, async (t) => {
      const { hook, reads, writes, onChanged } = fixture(t);
      const pending = startMutation(hook, action);
      hook.render();
      hook.render(null);
      hook.render("demo-photo-recovery-602");
      reads[1].response.resolve(Response.json({ ok: false, error: "synthetic current list failure" }, { status: 409 }));
      await hook.flush();
      assert.equal(hook.value.loadError, true);
      assert.equal(hook.value.status, "synthetic current list failure");
      const updates = hook.stateUpdates;

      writes[0].response.resolve(rejected
        ? Response.json({ ok: false, error: "synthetic old mutation rejection" }, { status: 409 })
        : Response.json({ ok: true, photos: ["obsolete.jpg"] }));
      const result = await pending;
      if (action === "delete") assert.equal(result, false);
      await hook.flush();
      assert.deepEqual(hook.value.photos, []);
      assert.equal(hook.value.loadError, true);
      assert.equal(hook.value.status, "synthetic current list failure");
      assert.equal(hook.value.busy, false);
      assert.equal(hook.stateUpdates, updates);
      assert.equal(reads.length, 2, "the stale error must not start another GET");
      assert.equal(onChanged.mock.callCount(), 0);
    });

    test(`an unmounted ${action} ignores a delayed ${rejected ? "rejection" : "success"}`, async (t) => {
      const { hook, reads, writes, onChanged } = fixture(t);
      const pending = startMutation(hook, action);
      hook.render();
      hook.unmount();
      const updates = hook.stateUpdates;
      writes[0].response.resolve(rejected
        ? Response.json({ ok: false, error: "synthetic unmounted mutation rejection" }, { status: 409 })
        : Response.json({ ok: true, photos: ["obsolete.jpg"] }));
      const result = await pending;
      if (action === "delete") assert.equal(result, false);
      assert.equal(hook.stateUpdates, updates, "cleanup must invalidate even a matching meeting ID");
      assert.equal(reads.length, 1);
      assert.equal(onChanged.mock.callCount(), 0);
    });
  }

  test(`a list reload within the same visit does not invalidate an active ${action}`, async (t) => {
    const { hook, reads, writes, onChanged } = fixture(t);
    const pending = startMutation(hook, action);
    hook.render();
    hook.value.reload();
    hook.render();
    assert.equal(reads.length, 2);
    reads[1].response.resolve(Response.json({ ok: true, photos: ["before-response.jpg"] }));
    await hook.flush();
    assert.equal(hook.value.busy, true);
    assert.deepEqual(hook.value.photos, ["before-response.jpg"]);

    writes[0].response.resolve(Response.json({ ok: true, photos: ["committed.jpg"] }));
    const result = await pending;
    if (action === "delete") assert.equal(result, true);
    await hook.flush();
    assert.deepEqual(hook.value.photos, ["committed.jpg"]);
    assert.equal(hook.value.busy, false);
    assert.equal(hook.value.status, "");
    assert.equal(hook.value.loadError, false);
    assert.equal(reads.length, 2);
    assert.equal(onChanged.mock.callCount(), 1);
  });
}

test("a previous visit's multi-file upload cannot write progress after returning to the same meeting", async (t) => {
  const { hook, reads, writes, onChanged } = fixture(t);
  const pending = hook.value.upload([
    new File(["synthetic first photo"], "old-first.jpg", { type: "image/jpeg" }),
    new File(["synthetic second photo"], "old-second.jpg", { type: "image/jpeg" }),
  ]);
  hook.render();
  assert.match(hook.value.status, /1\/2/);
  hook.render(null);
  hook.render("demo-photo-recovery-602");
  reads[1].response.resolve(Response.json({ ok: true, photos: ["authoritative.jpg"] }));
  await hook.flush();
  const updates = hook.stateUpdates;

  writes[0].response.resolve(Response.json({ ok: true, photos: ["old-first.jpg"] }));
  await hook.flush();
  assert.equal(writes.length, 2, "the delayed progress callback runs when the second file starts");
  assert.equal(hook.value.status, "", "old progress must not appear in the returned visit");
  assert.equal(hook.value.busy, false);
  assert.equal(hook.stateUpdates, updates);
  writes[1].response.resolve(Response.json({ ok: false, error: "synthetic old file rejection" }, { status: 409 }));
  await pending;
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["authoritative.jpg"]);
  assert.equal(hook.value.status, "");
  assert.equal(hook.value.busy, false);
  assert.equal(hook.value.loadError, false);
  assert.equal(hook.stateUpdates, updates);
  assert.equal(reads.length, 2);
  assert.equal(onChanged.mock.callCount(), 0);
});

// The server broadcasts a successful deletion before its HTTP response. The
// photo viewer clears or clamps its selection only when remove() reports true,
// so that report must not depend on the returned list still being eligible.
test("a deletion whose own live broadcast arrives first still reports success", async (t) => {
  const globals = globalThis as unknown as Record<string, unknown>;
  const saved = new Map<string, PropertyDescriptor | undefined>(
    ["window", "document", "location", "WebSocket"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]),
  );
  class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    static instances: Socket[] = [];
    readyState = 0;
    onopen = () => {};
    onclose = () => {};
    onmessage = (_event: { data: string }) => {};
    constructor(_url: string) { Socket.instances.push(this); }
    send(_message: string): void {}
  }
  t.after(() => {
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });
  globals.window = { setTimeout: () => 0, clearTimeout: () => {}, addEventListener: () => {} };
  globals.document = { addEventListener: () => {} };
  globals.location = { protocol: "http:", host: "localhost" };
  globals.WebSocket = Socket;
  startLive();
  const socket = Socket.instances[0];
  socket.readyState = Socket.OPEN;
  socket.onopen();

  const { hook, reads, writes } = fixture(t);
  reads[0].response.resolve(Response.json({ ok: true, photos: ["only.jpg"] }));
  await hook.flush();
  assert.deepEqual(hook.value.photos, ["only.jpg"]);

  const pending = hook.value.remove("only.jpg");
  hook.render();
  assert.equal(writes.length, 1);
  socket.onmessage({ data: JSON.stringify({ t: "photos", session_id: "demo-photo-recovery-602", photos: [], v: 1 }) });
  hook.render();
  assert.deepEqual(hook.value.photos, [], "the own broadcast already removed the photo");
  writes[0].response.resolve(Response.json({ ok: true, photos: [] }));
  assert.equal(await pending, true, "the viewer must learn that its deletion succeeded");
  hook.render();
  assert.deepEqual(hook.value.photos, []);
  assert.equal(hook.value.status, "");
  assert.equal(hook.value.busy, false);
  assert.equal(reads.length, 1, "a confirmed deletion needs no recovery read");
});
