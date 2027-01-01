import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { type Bucket, type Env } from "./index.ts";
import { mintKey } from "./token.ts";

class MemoryBucket implements Bucket {
  objects = new Map<string, Uint8Array>();
  beforePut?: (key: string, value: ArrayBuffer | string) => Promise<void>;
  async put(key: string, value: ArrayBuffer | string) {
    await this.beforePut?.(key, value);
    this.objects.set(key, typeof value === "string" ? new TextEncoder().encode(value) : new Uint8Array(value));
  }
  async get(key: string) {
    const v = this.objects.get(key);
    if (!v) return null;
    return { arrayBuffer: async () => v.slice().buffer, text: async () => new TextDecoder().decode(v) };
  }
  async head(key: string) {
    const v = this.objects.get(key);
    return v ? { size: v.byteLength } : null;
  }
  async list({ prefix, cursor, startAfter }: { prefix: string; cursor?: string; startAfter?: string }) {
    const keys = [...this.objects.keys()].filter((k) => k.startsWith(prefix) && (!startAfter || k > startAfter)).sort();
    const start = cursor ? Number(cursor) : 0;
    const page = keys.slice(start, start + 2);
    return {
      objects: page.map((key) => ({ key, size: this.objects.get(key)!.byteLength })),
      truncated: start + 2 < keys.length,
      cursor: String(start + 2),
    };
  }
  async delete(keys: string | string[]) {
    for (const k of Array.isArray(keys) ? keys : [keys]) this.objects.delete(k);
  }
}

const SECRET = "test-secret";
const ORIGIN = "https://minutes.example";
const env = (): Env => ({
  INTAKE: new MemoryBucket(), INTAKE_KEY_SECRET: SECRET, PULL_TOKEN: "pull-token",
  ALLOWED_ORIGINS: ORIGIN, PART_MAX_BYTES: "8",
});
const later = () => Math.floor(Date.now() / 1000) + 3600;
const ID = "b1c2d3e4-f5a6";

async function call(e: Env, method: string, path: string, opts: { key?: string; body?: BodyInit; pull?: boolean } = {}) {
  const headers: Record<string, string> = { Origin: ORIGIN };
  if (opts.key) headers.Authorization = `Intake ${opts.key}`;
  if (opts.pull) headers.Authorization = "Bearer pull-token";
  const resp = await worker.fetch(new Request(`https://intake.example${path}`, { method, headers, body: opts.body }), e);
  const type = resp.headers.get("Content-Type") || "";
  const body: any = type.includes("json") ? await resp.json() : new Uint8Array(await resp.arrayBuffer());
  return { resp, body };
}

test("recording mic events ride the pause mark and the puller reads them (#552)", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const pause = (body: unknown) =>
    call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key, body: JSON.stringify(body) });
  const listing = async () => (await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body;
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  assert.equal((await listing()).mic_events, undefined);  // an old device sends no field

  // A mic-only report needs no paused value and leaves the pause mark alone.
  const events = [{ sec: 12, kind: "hidden", gap_sec: 6 }, { sec: 40, kind: "restarted" }];
  assert.deepEqual((await pause({ mic_events: events })).body, { ok: true, mic_kept: true });
  assert.equal((await listing()).paused, false);
  assert.deepEqual((await listing()).mic_events, events);
  // Paused and mic events can arrive together; repeats are idempotent.
  assert.deepEqual((await pause({ paused: true, mic_events: events })).body, { ok: true, paused: true, mic_kept: true });
  assert.deepEqual((await pause({ paused: true, mic_events: events })).body, { ok: true, paused: true, mic_kept: true });
  assert.deepEqual((await listing()).mic_events, events);

  // Bad input is still refused; the pull side cannot set it.
  assert.equal((await pause({})).resp.status, 400);
  assert.equal((await pause({ mic_events: "nope" })).resp.status, 400);
  assert.equal((await pause({ paused: "yes", mic_events: events })).resp.status, 400);
  assert.notEqual((await call(e, "PUT", `/intake/v1/pull/${ID}/pause`, { pull: true, body: JSON.stringify({ paused: true }) })).resp.status, 200);

  // Sealed: refused.
  const seal = JSON.stringify({ parts: 1, bytes: 2, sha256: null, meta: { kind: "recording", produced: 1 } });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal })).resp.status, 200);
  assert.equal((await pause({ mic_events: events })).resp.status, 409);
});

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

test("concurrent reports retain the longest list when the recorder ends without a seal (#552)", async (t) => {
  for (const delayedLength of [1, 2]) {
    await t.test(`delay the ${delayedLength}-event storage write`, async () => {
      const e = env(), bucket = e.INTAKE as MemoryBucket;
      const key = await mintKey(SECRET, "user@example.com", later());
      const events = [{ sec: 12, kind: "suspended", gap_sec: 6 }, { sec: 40, kind: "restarted" }];
      const report = (length: number) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, {
        key, body: JSON.stringify({ mic_events: events.slice(0, length) }),
      });
      assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/start`, {
        key, body: JSON.stringify({ kind: "recording", start: {} }),
      })).resp.status, 200);
      assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" })).resp.status, 200);

      const entered = deferred(), release = deferred();
      bucket.beforePut = async (writeKey, value) => {
        if (!writeKey.startsWith(`items/${ID}/mic-events`) || typeof value !== "string") return;
        if ((JSON.parse(value) as unknown[]).length !== delayedLength) return;
        entered.resolve();
        await release.promise;
      };
      const delayed = report(delayedLength);
      try {
        await entered.promise;
        // The independent request finishes while the first request's storage write is pending.
        const completed = await report(delayedLength === 1 ? 2 : 1);
        assert.equal(completed.resp.status, 200);
        assert.deepEqual(completed.body, { ok: true, mic_kept: true });
      } finally {
        bucket.beforePut = undefined;
        release.resolve();
        const completed = await delayed;
        assert.equal(completed.resp.status, 200);
        assert.deepEqual(completed.body, { ok: true, mic_kept: true });
      }

      // The recorder is gone: no periodic resend, stop metadata or seal follows either acknowledgement.
      // A fresh request environment reads only persisted Worker state after the host comes online.
      const pullEnv = { ...env(), INTAKE: bucket };
      assert.deepEqual((await call(pullEnv, "GET", "/intake/v1/pull/open", { pull: true })).body.items, [ID]);
      assert.equal((await call(pullEnv, "GET", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 404);
      assert.equal(bucket.objects.has(`items/${ID}/seal.json`), false);
      const listing = await call(pullEnv, "GET", `/intake/v1/pull/${ID}/parts?after=0`, { pull: true });
      assert.equal(listing.resp.status, 200);
      assert.deepEqual(listing.body, { ok: true, parts: [], paused: false, mic_events: events });
      assert.deepEqual((await call(pullEnv, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body.parts,
        [{ seq: 0, size: 2 }]);
    });
  }
});

test("reordered, empty and invalid padded reports cannot replace more valid events (#552)", async () => {
  const e = env(), bucket = e.INTAKE as MemoryBucket;
  const key = await mintKey(SECRET, "user@example.com", later());
  const pause = (body: unknown) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key, body: JSON.stringify(body) });
  const listing = async () => (await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body;
  const events = [{ sec: 0, kind: "hidden", gap_sec: 0 }, { sec: 86400, kind: "ended" }];
  assert.equal((await pause({ mic_events: events })).resp.status, 200);
  const expected = JSON.stringify(events);
  const saved = [...bucket.objects.entries()].find(([, bytes]) => new TextDecoder().decode(bytes) === expected);
  assert.ok(saved);

  assert.deepEqual((await pause({ mic_events: events.slice(0, 1) })).body, { ok: true, mic_kept: true });
  assert.equal((await pause({ paused: true, mic_events: [] })).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events);
  const invalid = [null, [], false, { kind: "bogus", sec: 1 }, { kind: "ended", sec: -1 },
    { kind: "ended", sec: 1e100 }, { kind: "ended", sec: true }, { kind: "ended", sec: "12" },
    { kind: "ended", sec: 86400.1 }];
  assert.equal((await pause({ mic_events: [events[0], ...invalid] })).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events);
  assert.deepEqual(bucket.objects.get(saved[0]), saved[1], "the acknowledged longer report's bytes survive");
  assert.equal((await listing()).paused, true);

  // Only the host's first 30 positions count; invalid padding cannot promote a shorter valid list.
  assert.equal((await pause({ mic_events: [...Array(30).fill(null), ...events] })).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events);
  // Invalid optional gaps are omitted without discarding otherwise valid events.
  assert.equal((await pause({ mic_events: [
    { sec: 1, kind: "suspended", gap_sec: -1 }, { sec: 2, kind: "hidden", gap_sec: 1e100 },
    { sec: 3, kind: "restarted", gap_sec: 12 },
  ] })).resp.status, 200);
  assert.deepEqual((await listing()).mic_events,
    [{ sec: 1, kind: "suspended" }, { sec: 2, kind: "hidden" }, { sec: 3, kind: "restarted" }]);
});

test("mic report bounds and errors leave the acknowledged list and pause mark intact (#552)", async () => {
  const e = env(), bucket = e.INTAKE as MemoryBucket;
  const key = await mintKey(SECRET, "user@example.com", later());
  const pauseRaw = (body: string) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key, body });
  const events = Array.from({ length: 31 }, (_, sec) => ({ sec, kind: "restarted" }));
  assert.equal((await pauseRaw(JSON.stringify({ paused: true, mic_events: events }))).resp.status, 200);
  const stored = new Map([...bucket.objects].map(([name, bytes]) => [name, bytes.slice()]));
  const malformed = [
    ...["null", "[]", "-1", "{"].map((raw) => ({ raw, error: "일시정지 형식이 올바르지 않습니다." })),
    ...[{ length: -1 }, { length: 1e100 }, null].map((mic_events) => ({
      raw: JSON.stringify({ mic_events }), error: "사건 목록 형식이 올바르지 않습니다.",
    })),
  ];
  for (const { raw, error } of malformed) {
    const bad = await pauseRaw(raw);
    assert.equal(bad.resp.status, 400);
    assert.deepEqual(bad.body, { ok: false, block: "bad-pause", error });
    assert.equal(typeof bad.body.error, "string");
    assert.ok(bad.body.error.length > 0);
  }
  const huge = await pauseRaw(JSON.stringify({ paused: false, mic_events: ["x".repeat(32769)] }));
  assert.equal(huge.resp.status, 413);
  assert.deepEqual(huge.body, { ok: false, block: "mic-too-large", error: "사건 목록이 너무 큽니다." });
  assert.deepEqual(bucket.objects, stored);
  const listing = await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true });
  assert.equal(listing.body.paused, true);
  assert.deepEqual(listing.body.mic_events, events.slice(0, 30));
});

test("upgrading preserves legacy reports and selects count slots across listing pages (#552)", async () => {
  const e = env(), bucket = e.INTAKE as MemoryBucket;
  const key = await mintKey(SECRET, "user@example.com", later());
  const events = Array.from({ length: 30 }, (_, sec) => ({ sec, kind: "restarted" }));
  // This is the on-disk format written by the preceding Worker version.
  await bucket.put(`items/${ID}/mic-events`, JSON.stringify(events.slice(0, 5)));
  const report = (count: number) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, {
    key, body: JSON.stringify({ mic_events: events.slice(0, count) }),
  });
  const listing = async () => (await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body;
  assert.equal((await report(1)).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events.slice(0, 5));
  for (const count of [0, 2, 9, 10, 30, 20, 3]) assert.equal((await report(count)).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events);
  assert.ok([...bucket.objects.keys()].filter((name) => name.startsWith(`items/${ID}/mic-events/`)).length <= 31);
  // A corrupt legacy value must not hide reports written by this Worker.
  await bucket.put(`items/${ID}/mic-events`, "{");
  assert.deepEqual((await listing()).mic_events, events);
});

test("a failed report write preserves acknowledged bytes through retry and reload (#552)", async () => {
  const e = env(), bucket = e.INTAKE as MemoryBucket;
  const key = await mintKey(SECRET, "user@example.com", later());
  const events = [{ sec: 1, kind: "suspended", gap_sec: 0 }, { sec: 2, kind: "restarted" },
    { sec: 3, kind: "ended" }];
  const report = (count: number) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, {
    key, body: JSON.stringify({ mic_events: events.slice(0, count) }),
  });
  assert.equal((await report(2)).resp.status, 200);
  const stored = new Map([...bucket.objects].map(([name, bytes]) => [name, bytes.slice()]));
  bucket.beforePut = async (writeKey) => {
    if (writeKey.startsWith(`items/${ID}/mic-events`)) throw new Error("synthetic storage failure");
  };
  try {
    await assert.rejects(() => report(3), /synthetic storage failure/);
  } finally {
    bucket.beforePut = undefined;
  }
  assert.deepEqual(bucket.objects, stored);
  const reloaded = { ...env(), INTAKE: bucket };
  const listing = async () => (await call(reloaded, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body;
  assert.deepEqual((await listing()).mic_events, events.slice(0, 2));
  assert.equal((await report(3)).resp.status, 200);
  assert.equal((await report(2)).resp.status, 200);
  assert.deepEqual((await listing()).mic_events, events);
  for (const [name, bytes] of stored) assert.deepEqual(bucket.objects.get(name), bytes);
});
