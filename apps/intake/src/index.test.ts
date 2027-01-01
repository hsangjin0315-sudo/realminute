import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { type Bucket, type Env } from "./index.ts";
import { b64url, mintKey, sameText, verifyKey } from "./token.ts";

class MemoryBucket implements Bucket {
  objects = new Map<string, Uint8Array>();
  async put(key: string, value: ArrayBuffer | string) {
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
  // 한 쪽에 2개씩 돌려 이어받기(cursor)도 시험한다.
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
const ID = "a1b2c3d4-e5f6";

async function call(e: Env, method: string, path: string, opts: { key?: string; body?: BodyInit; pull?: boolean } = {}) {
  const headers: Record<string, string> = { Origin: ORIGIN };
  if (opts.key) headers.Authorization = `Intake ${opts.key}`;
  if (opts.pull) headers.Authorization = "Bearer pull-token";
  const resp = await worker.fetch(new Request(`https://intake.example${path}`, { method, headers, body: opts.body }), e);
  const type = resp.headers.get("Content-Type") || "";
  const body: any = type.includes("json") ? await resp.json() : new Uint8Array(await resp.arrayBuffer());
  return { resp, body };
}

test("intake key round trip, expiry and tampering", async () => {
  const key = await mintKey(SECRET, "user@example.com", later());
  assert.equal(await verifyKey(SECRET, key), "user@example.com");
  assert.equal(await verifyKey("other", key), null);
  assert.equal(await verifyKey(SECRET, await mintKey(SECRET, "user@example.com", 1000)), null);
  const [v, , exp, sig] = key.split(".");
  assert.equal(await verifyKey(SECRET, [v, btoa("x@example.com"), exp, sig].join(".")), null);
});

test("a failed pull listing logs its stage and the caller's request ID", async (t) => {
  const e = env();
  const requestId = "a".repeat(32);
  const ray = "0123456789abcdef-NRT";
  const logged = t.mock.method(console, "error", () => {});
  const failed = t.mock.method(e.INTAKE, "list", async ({ prefix }: { prefix: string }) => {
    if (prefix.endsWith("/p/")) throw new Error("Synthetic storage exception with request contents");
    return { objects: [], truncated: false };
  });
  const req = () => new Request(`https://intake.example/intake/v1/pull/${ID}/parts`, {
    headers: { Authorization: "Bearer pull-token", "X-RealMinute-Request-ID": requestId, "CF-Ray": ray },
  });
  const resp = await worker.fetch(req(), e);
  assert.equal(resp.status, 500);
  assert.deepEqual(await resp.json(), {
    ok: false, block: "parts-unavailable", error: "음성 목록을 읽지 못했습니다.", request_id: requestId,
  });
  assert.equal(logged.mock.callCount(), 1);
  const [event] = logged.mock.calls[0].arguments;
  assert.deepEqual(event, {
    event: "intake_parts_failed", request_id: requestId, step: "part_index", status: 500,
    timestamp: event.timestamp, cf_ray: ray,
  });
  assert.equal(new Date(event.timestamp).toISOString(), event.timestamp);

  failed.mock.restore();
  const recovered = await worker.fetch(req(), e);
  assert.equal(recovered.status, 200);
  assert.deepEqual(await recovered.json(), { ok: true, parts: [], paused: false });
  assert.equal(logged.mock.callCount(), 1);
});

test("a capable puller still gets the audio index when either status read fails", async (t) => {
  const e = env();
  await e.INTAKE.put(`items/${ID}/p/000000`, "abcd");
  await e.INTAKE.put(`items/${ID}/pause`, "1");
  const read = e.INTAKE.get.bind(e.INTAKE);
  const recorded = t.mock.method(console, "error", () => {});
  const headers = { Authorization: "Bearer pull-token", "X-RealMinute-Request-ID": "a".repeat(32) };
  const url = `https://intake.example/intake/v1/pull/${ID}/parts`;
  let missing = "pause";
  t.mock.method(e.INTAKE, "get", async (key: string) => {
    if (key.endsWith(`/${missing}`)) throw new Error("Synthetic storage exception");
    return read(key);
  });
  assert.equal((await worker.fetch(new Request(url, { headers }), e)).status, 500);
  const req = () => new Request(url, { headers: { ...headers, "X-RealMinute-Partial-Listing": "1" } });
  const withoutPause = await worker.fetch(req(), e);
  assert.equal(withoutPause.status, 200);
  assert.deepEqual(await withoutPause.json(), { ok: true, parts: [{ seq: 0, size: 4 }], unavailable: ["pause"] });
  missing = "mic-events";
  const withoutMic = await worker.fetch(req(), e);
  assert.equal(withoutMic.status, 200);
  assert.deepEqual(await withoutMic.json(), {
    ok: true, parts: [{ seq: 0, size: 4 }], paused: true, unavailable: ["mic_events"],
  });
  assert.deepEqual(recorded.mock.calls.map(({ arguments: [event] }) => [event.step, event.status]), [
    ["pause", 500], ["pause", 200], ["mic_events", 200],
  ]);
});

// 서버(Python `realminute.intake.mint_intake_key`) 시험에도 같은 값이 있다. 두 구현이 같은 열쇠를 만든다.
test("key format matches the server", async () => {
  assert.equal(await mintKey(SECRET, "user@example.com", 4102444800),
    "v1.dXNlckBleGFtcGxlLmNvbQ.4102444800.YBNZgLcsjhbirRqBRVFBlpgxXFG95FFH3r_3uz_Sae8");
});

test("parts, resume, seal, pull and delete", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { body: "abc" })).resp.status, 401);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "abcd" })).resp.status, 200);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/2`, { key, body: "ij" })).resp.status, 200);
  // 같은 번호를 다시 보내면 덮어쓴다.
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "abcd" })).resp.status, 200);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/1`, { key, body: "123456789" })).resp.status, 413);

  const status = await call(e, "GET", `/intake/v1/items/${ID}`, { key });
  assert.deepEqual(status.body, { ok: true, parts: [0, 2], bytes: 6, sealed: false });
  assert.equal(status.resp.headers.get("Access-Control-Allow-Origin"), ORIGIN);

  const seal = (p: number, b: number) => JSON.stringify({ parts: p, bytes: b, meta: { kind: "upload", query: "title=Demo" } });
  const gap = await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal(3, 10) });
  assert.equal(gap.resp.status, 409);
  assert.deepEqual((gap.body as any).missing, [1]);

  await call(e, "PUT", `/intake/v1/items/${ID}/parts/1`, { key, body: "efgh" });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal(3, 11) })).resp.status, 409);
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal(3, 10) })).resp.status, 200);
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal(3, 10) })).resp.status, 200);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/3`, { key, body: "zz" })).resp.status, 409);

  const other = await mintKey(SECRET, "other@example.com", later());
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key: other })).resp.status, 403);

  assert.equal((await call(e, "GET", "/intake/v1/pull", { key })).resp.status, 401);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body, { ok: true, items: [ID] });
  const sealed = (await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).body as any;
  assert.equal(sealed.seal.owner, "user@example.com");
  assert.equal(sealed.seal.meta.query, "title=Demo");
  const chunks: string[] = [];
  for (let i = 0; i < 3; i++) {
    chunks.push(new TextDecoder().decode((await call(e, "GET", `/intake/v1/pull/${ID}/parts/${i}`, { pull: true })).body as Uint8Array));
  }
  assert.equal(chunks.join(""), "abcdefghij");
  assert.equal((await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, []);
  assert.ok((e.INTAKE as MemoryBucket).objects.has(`items/${ID}/p/000002`), "the audio stays as the backup");
});

test("the puller reads the resume id only for the current pause mark", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const resumeId = "c".repeat(32);
  const mark = (body: unknown) => call(e, "PUT", `/intake/v1/items/${ID}/pause`, {
    key, body: JSON.stringify(body),
  });
  const listing = () => call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true });
  assert.equal((await mark({ paused: true, relay_resume_id: resumeId })).resp.status, 400);
  assert.equal((await mark({ paused: false, relay_resume_id: resumeId + "\n" })).resp.status, 400);
  assert.deepEqual((await mark({ paused: false, relay_resume_id: resumeId })).body,
    { ok: true, paused: false, relay_resume_id: resumeId });
  assert.deepEqual((await listing()).body, { ok: true, parts: [], paused: false, relay_resume_id: resumeId });
  assert.equal((await mark({ paused: true })).resp.status, 200);
  assert.deepEqual((await listing()).body, { ok: true, parts: [], paused: true });
  assert.equal((await mark({ paused: false })).resp.status, 200);
  assert.deepEqual((await listing()).body, { ok: true, parts: [], paused: false });
});

test("preflight answers only allowed origins", async () => {
  const e = env();
  const ok = await worker.fetch(new Request(`https://intake.example/intake/v1/items/${ID}/parts/0`, {
    method: "OPTIONS", headers: { Origin: ORIGIN } }), e);
  assert.equal(ok.headers.get("Access-Control-Allow-Origin"), ORIGIN);
  const no = await worker.fetch(new Request(`https://intake.example/intake/v1/items/${ID}/parts/0`, {
    method: "OPTIONS", headers: { Origin: "https://evil.example" } }), e);
  assert.equal(no.headers.get("Access-Control-Allow-Origin"), null);
});

test("the offline app serves only its fingerprinted fonts", async () => {
  const name = "meetings-font-C-__qv6_.woff2";
  const e: Env = { ...env(), ASSETS: { fetch: async (request: Request) => {
    assert.equal(new URL(request.url).pathname, "/" + name);
    return new Response(request.method === "HEAD" ? null : "synthetic font", {
      headers: { "Content-Type": "font/woff2" },
    });
  } } };
  const realFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(null, { status: 503 });
  try {
    const get = (file: string, method = "GET") =>
      worker.fetch(new Request("https://minutes.example/static/app/" + file, { method }), e);
    const font = await get(name);
    assert.equal(font.status, 200);
    assert.equal(font.headers.get("Content-Type"), "font/woff2");
    assert.equal(await font.text(), "synthetic font");
    const head = await get(name, "HEAD");
    assert.equal(head.status, 200);
    assert.equal(await head.text(), "");
    assert.equal((await get("other.woff2")).status, 503);
    assert.equal((await get("nested/" + name)).status, 503);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("pages come from the meeting server while it answers, from here when it does not", async () => {
  const e: Env = { ...env(), ASSETS: { fetch: async (r: Request) =>
    new Response(`asset ${new URL(r.url).pathname}`, { headers: { "Content-Type": "text/javascript" } }) } };
  const realFetch = globalThis.fetch;
  let origin: (r: Request) => Response | Promise<Response> = () => new Response("from server", { status: 200 });
  globalThis.fetch = (async (input: Request) => origin(input)) as typeof fetch;
  try {
    const get = (path: string, method = "GET") => worker.fetch(new Request(`https://minutes.example${path}`, { method }), e);
    assert.equal(await (await get("/meetings")).text(), "from server");
    origin = () => new Response(null, { status: 302, headers: { Location: "/login" } });
    assert.equal((await get("/meetings")).status, 302);  // 로그인 안내는 서버 몫

    origin = () => new Response("Cloudflare error 1033", { status: 530 });
    const shell = await get("/meetings");
    assert.equal(shell.status, 200);
    assert.match(await shell.text(), /data-offline="1"/);
    assert.equal(await (await get("/static/app/meetings-app.js")).text(), "asset /meetings-app.js");
    assert.equal((await get("/static/app/other.js")).status, 503);
    assert.equal((await get("/login", "POST")).status, 503);

    const api = await get("/api/meetings/upload", "POST");
    assert.equal(api.status, 503);  // 거절(4xx)이 아니라 연결 문제로 알린다
    assert.equal(((await api.json()) as any).block, "origin-down");

    origin = () => { throw new TypeError("network"); };
    assert.match(await (await get("/")).text(), /meetings-app\.js/);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("without assets a dead server is reported, not hidden", async () => {
  const realFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response("", { status: 530 })) as typeof fetch;
  try {
    assert.equal((await worker.fetch(new Request("https://minutes.example/meetings"), env())).status, 503);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("recording: start, parts while open, server relays and notes its session, seal closes", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const start = JSON.stringify({ kind: "recording", start: { title: "Demo", speech_language: "ko" } });
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: "{}" })).resp.status, 400);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: start })).resp.status, 200);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: start })).body.again, true);
  const other = JSON.stringify({ kind: "recording", start: { title: "Other" } });
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: other })).resp.status, 409);
  const stranger = await mintKey(SECRET, "other@example.com", later());
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key: stranger, body: "x" })).resp.status, 403);

  // 조각이 순서를 바꿔 도착한다(기기는 여럿을 함께 보낸다).
  for (const seq of [0, 1, 3]) await call(e, "PUT", `/intake/v1/items/${ID}/parts/${seq}`, { key, body: `p${seq}` });
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull/open", { pull: true })).body.items, [ID]);
  assert.equal((await call(e, "GET", "/intake/v1/pull/open")).resp.status, 401);
  assert.deepEqual((await call(e, "GET", `/intake/v1/pull/${ID}/start`, { pull: true })).body.start,
    { title: "Demo", speech_language: "ko" });
  const all = (await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body.parts;
  assert.deepEqual(all.map((p: { seq: number }) => p.seq), [0, 1, 3]);
  // 서버가 1번까지 빠짐없이 넣었다. 늦게 온 2번도 다음 목록에 나온다.
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/2`, { key, body: "p2" });
  const after = (await call(e, "GET", `/intake/v1/pull/${ID}/parts?after=1`, { pull: true })).body.parts;
  assert.deepEqual(after.map((p: { seq: number }) => p.seq), [2, 3]);
  assert.equal((await call(e, "GET", `/intake/v1/pull/${ID}/parts?after=x`, { pull: true })).resp.status, 400);

  assert.equal((await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: "bad id!" })).resp.status, 400);
  assert.equal((await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: "20261013_101500_Demo" })).resp.status, 200);
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body.session_id, "20261013_101500_Demo");

  const seal = JSON.stringify({ parts: 4, bytes: 8, sha256: null, meta: { kind: "recording", produced: 4 } });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull/open", { pull: true })).body.items, []);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, [ID]);
  assert.equal((await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, []);
  const after2 = (await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body;
  assert.deepEqual([after2.session_id, after2.done, after2.parts.length > 0], ["20261013_101500_Demo", true, true]);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" })).resp.status, 409);
});

test("a Korean-titled session id is accepted, so delete leaves the done marker the device waits for", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  const sid = "20261026_140605_회의";
  assert.equal((await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: sid })).resp.status, 200);
  assert.equal((await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: "../x" })).resp.status, 400);
  assert.equal((await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: "a b" })).resp.status, 400);
  await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true });
  const after = (await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body;
  assert.deepEqual([after.session_id, after.done], [sid, true]);
});

test("an abandoned open recording is removed with its item", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true });
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull/open", { pull: true })).body.items, []);
});

test("recording pause mark: device sets it, the server reads it with the part list, it is idempotent and ends with the item", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const pause = (paused: unknown, k = key) =>
    call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key: k, body: JSON.stringify({ paused }) });
  const listing = async () => (await call(e, "GET", `/intake/v1/pull/${ID}/parts`, { pull: true })).body;
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  assert.equal((await listing()).paused, false);

  assert.deepEqual((await pause(true)).body, { ok: true, paused: true });
  assert.equal((await pause(true)).resp.status, 200);  // repeat is fine
  const paused = await listing();
  assert.equal(paused.paused, true);
  assert.deepEqual(paused.parts.map((p: { seq: number }) => p.seq), [0]);
  assert.equal((await pause(false)).resp.status, 200);
  assert.equal((await listing()).paused, false);

  // Bad input, no key, someone else's recording.
  assert.equal((await pause("yes")).resp.status, 400);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key, body: "not json" })).resp.status, 400);
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/pause`, { body: JSON.stringify({ paused: true }) })).resp.status, 401);
  const stranger = await mintKey(SECRET, "other@example.com", later());
  assert.equal((await pause(true, stranger)).resp.status, 403);
  assert.equal((await listing()).paused, false);
  // The pull side cannot set it.
  assert.notEqual((await call(e, "PUT", `/intake/v1/pull/${ID}/pause`, { pull: true, body: JSON.stringify({ paused: true }) })).resp.status, 200);
  assert.equal((await listing()).paused, false);

  await pause(true);
  const seal = JSON.stringify({ parts: 1, bytes: 2, sha256: null, meta: { kind: "recording", produced: 1 } });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: seal })).resp.status, 200);
  assert.equal((await pause(false)).resp.status, 409);
});

async function handedOver(e: Env, sid: string) {
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/1`, { key, body: "p1" });
  await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: JSON.stringify({ parts: 2, bytes: 4, sha256: null, meta: { kind: "recording", produced: 2 } }) });
  await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: sid });
  await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true });
  return key;
}

test("a finished hand-over keeps the audio readable and is not offered to the server again", async () => {
  const e = env();
  const key = await handedOver(e, "20261013_101500_Demo");
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, []);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull/open", { pull: true })).body.items, []);
  assert.equal((await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).body.seal.parts, 2);
  assert.deepEqual((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body.parts, [0, 1]);
  assert.equal((await call(e, "GET", `/intake/v1/pull/${ID}/parts/1`, { pull: true })).resp.status, 200);
});

test("a retention setting never expires audio the server already received", async () => {
  const e = { ...env(), INTAKE_RETAIN_DAYS: "1" };
  const realNow = Date.now;
  await handedOver(e, "20261013_101500_Demo");
  Date.now = () => realNow() + 3 * 86400_000;
  try {
    assert.equal((await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 200);
    assert.ok((e.INTAKE as MemoryBucket).objects.has(`items/${ID}/p/000000`));
  } finally { Date.now = realNow; }
});

test("if unlisting fails after done is written, the device already sees done and the server retries", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body: JSON.stringify({ parts: 1, bytes: 2, sha256: null, meta: { kind: "recording", produced: 1 } }) });
  await call(e, "PUT", `/intake/v1/pull/${ID}/session`, { pull: true, body: "20261013_101500_Demo" });
  const bucket = e.INTAKE as MemoryBucket, realDelete = bucket.delete.bind(bucket);
  bucket.delete = async () => { throw new Error("R2 down"); };
  await assert.rejects(call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true }));
  bucket.delete = realDelete;
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body.done, true);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, [ID]);
  assert.equal((await call(e, "DELETE", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, []);
});

test("permanent delete erases the audio by session and leaves only what the device needs", async () => {
  const e = env();
  const sid = "20261013_101500_회의";
  const key = await handedOver(e, sid);
  const path = `/intake/v1/pull/by-session/${encodeURIComponent(sid)}`;
  assert.equal((await call(e, "DELETE", path, { key })).resp.status, 401);
  assert.deepEqual((await call(e, "GET", path, { pull: true })).body.items, [ID]);
  assert.deepEqual((await call(e, "DELETE", path, { pull: true })).body, { ok: true, complete: true });
  assert.deepEqual([...(e.INTAKE as MemoryBucket).objects.keys()].sort(),
    [`items/${ID}/done`, `items/${ID}/owner`, `items/${ID}/session`]);
  const status = (await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body;
  assert.deepEqual([status.done, status.parts], [true, []]);
  assert.deepEqual((await call(e, "DELETE", path, { pull: true })).body, { ok: true, complete: true }, "repeating is harmless");
  assert.equal((await call(e, "DELETE", "/intake/v1/pull/by-session/..%2Fx", { pull: true })).resp.status, 400);
});

test("a recording too long to erase in one request reports it is unfinished, and the next request carries on", async () => {
  const e = env();
  const sid = "20261013_101500_Demo";
  await handedOver(e, sid);
  const bucket = e.INTAKE as MemoryBucket;
  for (let i = 2; i < 60; i++) await bucket.put(`items/${ID}/p/${String(i).padStart(6, "0")}`, "x");
  const path = `/intake/v1/pull/by-session/${sid}`;
  let result = (await call(e, "DELETE", path, { pull: true })).body;
  assert.equal(result.complete, false);
  assert.ok(bucket.objects.has(`by-session/${sid}/${ID}`), "the link stays until the item is gone");
  for (let i = 0; i < 5 && !result.complete; i++) result = (await call(e, "DELETE", path, { pull: true })).body;
  assert.equal(result.complete, true);
  assert.ok(![...bucket.objects.keys()].some((k) => k.includes("/p/")));
});

test("an operator can revoke one intake key without affecting another user", async () => {
  const e = env();
  const key = await mintKey(SECRET, "revoked@example.com", later());
  const other = await mintKey(SECRET, "other@example.com", later());
  const denied = await call(e, "POST", "/intake/v1/pull/revoke-key", { key, body: JSON.stringify({ key }) });
  assert.equal(denied.resp.status, 401);
  const revoked = await call(e, "POST", "/intake/v1/pull/revoke-key", { pull: true, body: JSON.stringify({ key }) });
  assert.equal(revoked.resp.status, 200);
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).resp.status, 401);
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key: other })).resp.status, 200);
});

test("non-canonical base64url, UTF-8 BOM, and leading-zero exp variants cannot bypass a revoked key", async () => {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const flipLowBit = (segment: string) => {
    const idx = alphabet.indexOf(segment[segment.length - 1]);
    assert.ok(idx >= 0);
    return segment.slice(0, -1) + alphabet[idx ^ 1];
  };
  const e = env();
  const key = await mintKey(SECRET, "revoked@example.com", later());
  const validKey = await mintKey(SECRET, "user+tag@example.com", later());
  assert.equal(await verifyKey(SECRET, validKey), "user+tag@example.com");
  const [v, emailSeg, exp, sig] = key.split(".");
  const sigVariant = [v, emailSeg, exp, flipLowBit(sig)].join(".");
  const emailVariant = [v, flipLowBit(emailSeg), exp, sig].join(".");
  const expVariant = [v, emailSeg, `0${exp}`, sig].join(".");
  const bomEmail = new Uint8Array([0xef, 0xbb, 0xbf, ...new TextEncoder().encode("revoked@example.com")]);
  const bomVariant = [v, b64url(bomEmail), exp, sig].join(".");
  assert.equal(await verifyKey(SECRET, sigVariant), null);
  assert.equal(await verifyKey(SECRET, emailVariant), null);
  assert.equal(await verifyKey(SECRET, expVariant), null);
  assert.equal(await verifyKey(SECRET, bomVariant), null);
  const revoked = await call(e, "POST", "/intake/v1/pull/revoke-key", { pull: true, body: JSON.stringify({ key }) });
  assert.equal(revoked.resp.status, 200);
  for (const variant of [key, sigVariant, emailVariant, expVariant, bomVariant]) {
    assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key: variant })).resp.status, 401);
  }
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key: validKey })).resp.status, 200);
});

test("oversized pause, start, and seal requests are rejected with 413", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const bigPause = JSON.stringify({ paused: true, pad: "x".repeat(70 * 1024) });
  const pauseRes = await call(e, "PUT", `/intake/v1/items/${ID}/pause`, { key, body: bigPause });
  assert.equal(pauseRes.resp.status, 413);
  assert.equal(pauseRes.body.block, "pause-too-large");

  const reqWithLength = async (method: string, path: string, len: number) => {
    const resp = await worker.fetch(new Request(`https://intake.example${path}`, {
      method,
      headers: { Origin: ORIGIN, Authorization: `Intake ${key}`, "Content-Length": String(len) },
      body: "{}",
    }), e);
    return { resp, body: await resp.json() as { block?: string } };
  };
  const startHeader = await reqWithLength("PUT", `/intake/v1/items/${ID}/start`, 300 * 1024);
  assert.equal(startHeader.resp.status, 413);
  assert.equal(startHeader.body.block, "start-too-large");
  const pauseHeader = await reqWithLength("PUT", `/intake/v1/items/${ID}/pause`, 70 * 1024);
  assert.equal(pauseHeader.resp.status, 413);
  assert.equal(pauseHeader.body.block, "pause-too-large");
  const sealHeader = await reqWithLength("POST", `/intake/v1/items/${ID}/seal`, 300 * 1024);
  assert.equal(sealHeader.resp.status, 413);
  assert.equal(sealHeader.body.block, "meta-too-large");
});

test("sealed unpulled audio expires after 30 days and keeps an explicit tombstone", async () => {
  const e = { ...env(), INTAKE_RETAIN_DAYS: "30" }, bucket = e.INTAKE;
  const key = await mintKey(SECRET, "user@example.com", later());
  await bucket.put(`items/${ID}/owner`, "user@example.com");
  await bucket.put(`items/${ID}/p/000000`, "synthetic");
  await bucket.put(`items/${ID}/seal.json`, JSON.stringify({ sealed_at: new Date(Date.now() - 31 * 86400_000).toISOString() }));
  await bucket.put(`sealed/${ID}`, "1");
  const expired = await call(e, "GET", `/intake/v1/items/${ID}`, { key });
  assert.equal(expired.resp.status, 410);
  assert.equal(expired.body.block, "intake-expired");
  assert.equal(await bucket.head(`items/${ID}/p/000000`), null);
  assert.equal(await bucket.head(`sealed/${ID}`), null);
  assert.ok(await bucket.head(`items/${ID}/expired`));
  assert.equal((await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "fresh" })).resp.status, 410);
});

test("without a retention setting, sealed unpulled audio is kept however old", async () => {
  const e = env(), bucket = e.INTAKE;
  const key = await mintKey(SECRET, "user@example.com", later());
  await bucket.put(`items/${ID}/owner`, "user@example.com");
  await bucket.put(`items/${ID}/p/000000`, "synthetic");
  await bucket.put(`items/${ID}/seal.json`, JSON.stringify({ sealed_at: new Date(Date.now() - 400 * 86400_000).toISOString() }));
  await bucket.put(`sealed/${ID}`, "1");
  const kept = await call(e, "GET", `/intake/v1/items/${ID}`, { key });
  assert.equal(kept.resp.status, 200);
  assert.equal(kept.body.expires_at, undefined);
  assert.ok(await bucket.head(`items/${ID}/p/000000`));
  assert.equal((await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).resp.status, 200);
  assert.equal(await bucket.head(`items/${ID}/expired`), null);
});

test("a puller failure reaches the original owner's status response", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await e.INTAKE.put(`items/${ID}/owner`, "user@example.com");
  const out = await call(e, "PUT", `/intake/v1/pull/${ID}/failure`, { pull: true, body: JSON.stringify({ error: "Synthetic stop failed" }) });
  assert.equal(out.resp.status, 200);
  assert.equal((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body.failure, "Synthetic stop failed");
});

test("a seal may declare the parts no copy holds; it must name exactly the missing ones", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  for (const seq of [0, 2, 3]) await call(e, "PUT", `/intake/v1/items/${ID}/parts/${seq}`, { key, body: `p${seq}` });
  const seal = (loss: Record<string, unknown>, parts = 5) =>
    JSON.stringify({ parts, bytes: 6, sha256: null, ...loss, meta: { kind: "recording", produced: parts } });
  const post = (body: string) => call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body });

  const plain = await post(seal({}));
  assert.equal(plain.resp.status, 409);
  assert.deepEqual([plain.body.missing, plain.body.extra], [[1, 4], []]);
  const short = await post(seal({ unrecoverable_chunks: [1] }));
  assert.equal(short.resp.status, 409, "an undeclared missing part still refuses");
  assert.deepEqual(short.body.missing, [4]);
  const holds = await post(seal({ unrecoverable_chunks: [1, 2, 4] }));
  assert.equal(holds.resp.status, 409, "declaring a part the cloud holds refuses");
  assert.deepEqual([holds.body.missing, holds.body.held], [[], [2]]);
  const extra = await post(seal({ unrecoverable_chunks: [1] }, 3));
  assert.equal(extra.resp.status, 409, "a part above the count still refuses");
  assert.deepEqual(extra.body.extra, [3]);
  for (const bad of [{ unrecoverable_chunks: [1, 1, 4] }, { unrecoverable_chunks: [1, 5] }, { unrecoverable_chunks: [] },
    { unrecoverable_chunks: ["1"] }, { unrecoverable_bitmap: "!!" }, { unrecoverable_bitmap: "Eg" }, { unrecoverable_bitmap: "E g=" }, { unrecoverable_bitmap: btoa(String.fromCharCode(0x40)) },
    { unrecoverable_chunks: [1, 4], unrecoverable_bitmap: btoa(String.fromCharCode(0x12)) }]) {
    assert.equal((await post(seal(bad))).resp.status, 400, JSON.stringify(bad));
  }
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, []);

  assert.equal((await post(seal({ unrecoverable_bitmap: btoa(String.fromCharCode(0x12)) }))).resp.status, 200, "bits 1 and 4");
  const stored = (await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).body.seal;
  assert.equal(stored.unrecoverable_bitmap, btoa(String.fromCharCode(0x12)));
  assert.equal(stored.parts, 5);
  assert.deepEqual((await call(e, "GET", "/intake/v1/pull", { pull: true })).body.items, [ID]);
});

test("a declared list is stored sorted for the puller", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/1`, { key, body: "p1" });
  const body = JSON.stringify({ parts: 3, bytes: 2, sha256: null, unrecoverable_chunks: [2, 0], meta: { kind: "recording", produced: 3 } });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", `/intake/v1/pull/${ID}`, { pull: true })).body.seal.unrecoverable_chunks, [0, 2]);
});

test("a declaration the Worker accepts fits the server stop's bounds", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  const post = (parts: number, loss: Record<string, unknown>) => call(e, "POST", `/intake/v1/items/${ID}/seal`, {
    key, body: JSON.stringify({ parts, bytes: 2, sha256: null, ...loss, meta: { kind: "recording", produced: parts } }) });
  const range = (from: number, to: number) => Array.from({ length: to - from }, (_, i) => from + i);
  const bitmapOf = (bytes: number) => {
    const bits = new Uint8Array(bytes);
    bits[0] = 0b10;
    return btoa(String.fromCharCode(...bits));
  };
  assert.equal(bitmapOf(12501).length, 16668, "one byte over the server's bitmap bound still fits its character bound");
  assert.equal((await post(2, { unrecoverable_bitmap: bitmapOf(12501) })).resp.status, 400, "a bitmap the server would refuse");
  assert.equal((await post(202, { unrecoverable_chunks: range(1, 202) })).resp.status, 400, "a list above the device's switch to a bitmap");
  assert.equal((await post(2, { unrecoverable_bitmap: bitmapOf(12500) })).resp.status, 200, "the largest bitmap the server reads");
});

test("the longest declared list the device sends is accepted", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  await call(e, "PUT", `/intake/v1/items/${ID}/start`, { key, body: JSON.stringify({ kind: "recording", start: {} }) });
  await call(e, "PUT", `/intake/v1/items/${ID}/parts/0`, { key, body: "p0" });
  const body = JSON.stringify({ parts: 201, bytes: 2, sha256: null, unrecoverable_chunks: Array.from({ length: 200 }, (_, i) => i + 1),
    meta: { kind: "recording", produced: 201 } });
  assert.equal((await call(e, "POST", `/intake/v1/items/${ID}/seal`, { key, body })).resp.status, 200);
});

test("the puller receives the cloud receipt time for a stored recording part", async (t) => {
  const e = env();
  await e.INTAKE.put(`items/${ID}/p/000000`, "demo");
  const list = e.INTAKE.list.bind(e.INTAKE);
  const uploaded = new Date("2026-01-01T12:00:00Z");
  t.mock.method(e.INTAKE, "list", async (opts: Parameters<Bucket["list"]>[0]) => {
    const page = await list(opts);
    return { ...page, objects: page.objects.map((object) => ({ ...object, uploaded })) };
  });
  const request = new Request(`https://intake.example/intake/v1/pull/${ID}/parts`,
    { headers: { Authorization: "Bearer pull-token" } });
  const response = await worker.fetch(request, e);
  assert.equal(response.status, 200);
  assert.deepEqual((await response.json() as { parts: unknown[] }).parts,
    [{ seq: 0, size: 4, received_before: uploaded.toISOString() }]);
});

test("a recording cannot be started with another account's key", async () => {
  const e = env();
  const key = await mintKey(SECRET, "user@example.com", later());
  const hex = async (value: string) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)))]
    .map((v) => v.toString(16).padStart(2, "0")).join("");
  const start = async (account: string) => JSON.stringify({ kind: "recording", start: { title: "Synthetic", device_principal: await hex(account) } });
  const refused = await call(e, "PUT", "/intake/v1/items/item-other-account/start", { key, body: await start("maker@example.com") });
  assert.equal(refused.resp.status, 403);
  assert.equal(await e.INTAKE.head("/intake/v1/items/item-other-account/owner"), null, "the refused account does not claim the item");
  const accepted = await call(e, "PUT", "/intake/v1/items/item-other-account/start", { key, body: await start("user@example.com") });
  assert.equal(accepted.resp.status, 200);
});

test("sameText accepts only the identical string, whatever the length", async () => {
  assert.equal(await sameText("Bearer abc", "Bearer abc"), true);
  for (const other of ["Bearer abd", "Bearer ab", "Bearer abcd", ""]) {
    assert.equal(await sameText(other, "Bearer abc"), false, other);
  }
});
