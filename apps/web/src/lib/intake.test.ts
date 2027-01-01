// intake.ts 시험: 클라우드 접수로 조각 보내기. node --test로 실행한다(fetch는 가짜로 바꾼다).
import { describe, it, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { PART_BYTES, cachedIntake, forgetIntake, refreshIntake, sendViaIntake, sha256Hex, type IntakeCfg, type IntakeMeta } from "./intake.ts";
import { ApiError, retryable } from "./api.ts";
import { afterEach, mock } from "node:test";
import { INTAKE_KEY_FETCH_TIMEOUT_MS, awaitingKey, cloudIntakeKnown, cloudRecordingOn, ensureIntakeKey, intakeSender, recordKeyAnswer, cloudParts, sealRecordingItem, unrecoverableFields, UNRECOVERABLE_LIST_MAX, type IntakeSender } from "./intake.ts";

type Call = { method: string; url: string; auth: string; size: number };
let calls: Call[] = [];
let respond: (c: Call, body: unknown) => { status: number; body: Record<string, unknown> | string };

beforeEach(() => {
  calls = [];
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const body = init.body;
    const size = body instanceof Blob ? body.size : typeof body === "string" ? body.length : 0;
    const c = { method: init.method ?? "GET", url: String(url), auth: String((init.headers as any)?.Authorization ?? ""), size };
    calls.push(c);
    const r = respond(c, typeof body === "string" ? JSON.parse(body) : null);
    if (typeof r.body === "string") return new Response(r.body, { status: r.status, headers: { "Content-Type": "text/html" } });
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
});

const cfg: IntakeCfg = { url: "https://intake.example", key: "old-key", expiresAt: 4102444800 };
const meta: IntakeMeta = { kind: "upload", upload_query: "title=Demo&upload_key=k1", mime_type: "audio/webm", steps: [] };
const file = new Blob([new Uint8Array(PART_BYTES * 2 + 10).fill(7)]);
// 시험에서는 기다리지 않고 바로 다시 시도한다(untilSent 대신).
const send = async <T>(fn: () => Promise<T>): Promise<T> => {
  for (let i = 0; ; i++) {
    try { return await fn(); } catch (err) { if (!retryable(err) || i > 5) throw err; }
  }
};

describe("sendViaIntake", () => {
  it("받은 조각은 건너뛰고 나머지를 보낸 뒤 봉인한다", async () => {
    let seal: any = null;
    respond = (c, body) => {
      if (c.method === "GET") return { status: 200, body: { ok: true, parts: [1], bytes: PART_BYTES, sealed: false } };
      if (c.url.endsWith("/seal")) { seal = body; return { status: 200, body: { ok: true } }; }
      return { status: 200, body: { ok: true } };
    };
    await sendViaIntake(cfg, "item-1234", file, meta, send);
    assert.deepEqual(calls.filter((c) => c.method === "PUT").map((c) => c.url.split("/").pop()), ["0", "2"]);
    assert.equal(calls[1].size, PART_BYTES);
    assert.equal(calls[2].size, 10);
    assert.deepEqual({ ...seal, sha256: undefined }, { parts: 3, bytes: PART_BYTES * 2 + 10, sha256: undefined, meta });
    assert.equal(seal.sha256, await sha256Hex(file));
    assert.ok(calls.every((c) => c.auth === "Intake old-key"));
  });

  it("봉인이 빠진 조각을 알려 주면 그 조각만 다시 보낸다", async () => {
    let sealTries = 0;
    respond = (c) => {
      if (c.method === "GET") return { status: 200, body: { ok: true, parts: [], sealed: false } };
      if (c.url.endsWith("/seal")) {
        sealTries++;
        return sealTries === 1
          ? { status: 409, body: { ok: false, block: "parts-missing", missing: [1] } }
          : { status: 200, body: { ok: true } };
      }
      return { status: 200, body: { ok: true } };
    };
    await sendViaIntake(cfg, "item-1234", file, meta, send);
    assert.deepEqual(calls.filter((c) => c.method === "PUT").map((c) => c.url.split("/").pop()), ["0", "1", "2", "1"]);
    assert.equal(sealTries, 2);
  });

  it("이미 봉인됐으면 아무것도 보내지 않는다", async () => {
    respond = () => ({ status: 200, body: { ok: true, parts: [0, 1, 2], sealed: true } });
    await sendViaIntake(cfg, "item-1234", file, meta, send);
    assert.equal(calls.length, 1);
  });

  it("열쇠가 만료되면(401) 서버에서 새 열쇠를 받아 이어 보낸다", async () => {
    respond = (c) => {
      if (c.url === "/api/meetings/intake-key") {
        return { status: 200, body: { ok: true, enabled: true, url: "https://intake.example/", key: "new-key", expires_at: 4102444800 } };
      }
      if (c.auth === "Intake old-key") return { status: 401, body: { ok: false, block: "intake-key" } };
      if (c.method === "GET") return { status: 200, body: { ok: true, parts: [], sealed: false } };
      return { status: 200, body: { ok: true } };
    };
    await sendViaIntake(cfg, "item-1234", file, meta, send);
    const last = calls.filter((c) => c.url.startsWith("https://intake.example"));
    assert.equal(last[0].auth, "Intake old-key");
    assert.ok(last.slice(1).every((c) => c.auth === "Intake new-key"));
  });

  it("거절(4xx)은 그대로 알린다", async () => {
    respond = () => ({ status: 403, body: { ok: false, block: "intake-owner", error: "다른 사람이 시작한 접수입니다." } });
    await assert.rejects(sendViaIntake(cfg, "item-1234", file, meta, send), /다른 사람이 시작한 접수/);
  });
});

describe("엉뚱한 곳이 답할 때(와이파이 로그인 화면)", () => {
  it("조각 응답이 HTML이면 거절이 아니라 다시 보낸다", async () => {
    let html = 1;
    respond = (c) => {
      if (c.method === "GET") return { status: 200, body: { ok: true, parts: [0, 1], sealed: false } };
      if (c.method === "PUT" && html-- > 0) return { status: 200, body: "<html>Sign in to Wi-Fi</html>" };
      return { status: 200, body: { ok: true } };
    };
    await sendViaIntake(cfg, "item-1234", file, meta, send);
    assert.equal(calls.filter((c) => c.method === "PUT").length, 2);
  });

  it("열쇠 응답이 HTML이면 가진 열쇠를 지우지 않는다", async () => {
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "kept-key", expires_at: 4102444800 } });
    assert.equal((await refreshIntake())?.key, "kept-key");
    respond = () => ({ status: 200, body: "<html>Sign in to Wi-Fi</html>" });
    assert.equal((await refreshIntake())?.key, "kept-key");
  });
});

describe("refreshIntake", () => {
  it("서버가 접수를 쓰지 않으면 null", async () => {
    respond = () => ({ status: 200, body: { ok: true, enabled: false } });
    assert.equal(await refreshIntake(), null);
  });

  it("로그아웃하면 이 기기의 열쇠를 지운다", async () => {
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "mine", expires_at: 4102444800 } });
    assert.equal((await refreshIntake())?.key, "mine");
    forgetIntake();
    assert.equal(cachedIntake(), null);
  });
});

describe("ensureIntakeKey", () => {
  const NOW = 1780000000;
  const mint = async (key: string, expiresAt: number) => {
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key, expires_at: expiresAt } });
    forgetIntake();
    return (await refreshIntake())!;
  };

  it("쓸 만한 열쇠가 있으면 서버에 묻지 않고 돌려준다", async () => {
    await mint("kept-fresh", 4102444800);  // 먼 미래 만료: 다시 받아올 이유가 없다
    calls = [];
    assert.equal((await ensureIntakeKey(NOW))?.key, "kept-fresh");
    assert.equal(calls.length, 0);
  });

  it("만료가 가까우면 미리 새로 받는다", async () => {
    await mint("kept-old", NOW + 12 * 3600);  // 반나절 남음: 아직 쓸 수 있지만 곧 만료
    calls = [];
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "rotated", expires_at: 4102444800 } });
    assert.equal((await ensureIntakeKey(NOW))?.key, "rotated");
    assert.ok(calls.some((c) => c.url === "/api/meetings/intake-key"));
  });

  it("열쇠가 없거나 이미 못 쓰면 새로 받는다", async () => {
    for (const dead of [0, -5, NOW - 10]) {
      await mint("dead-key", dead);
      calls = [];
      respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "fresh", expires_at: 4102444800 } });
      assert.equal((await ensureIntakeKey(NOW))?.key, "fresh", `expires_at=${dead}`);
      assert.ok(calls.some((c) => c.url === "/api/meetings/intake-key"), `expires_at=${dead}`);
    }
    forgetIntake();
    calls = [];
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "first", expires_at: 4102444800 } });
    assert.equal((await ensureIntakeKey(NOW))?.key, "first");
    assert.ok(calls.some((c) => c.url === "/api/meetings/intake-key"));
  });
});

describe("recordKeyAnswer", () => {
  const issued = { status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "issued", expires_at: 4102444800, record: true } };
  afterEach(() => forgetIntake());

  it("열쇠가 있으면 서버에 묻지 않는다", async () => {
    forgetIntake();
    respond = () => issued;
    await refreshIntake();
    calls = [];
    await recordKeyAnswer();
    assert.equal(calls.length, 0);
  });

  it("열쇠가 없으면 받아 온 뒤 끝난다", async () => {
    forgetIntake();
    calls = [];
    respond = () => issued;
    await recordKeyAnswer();
    assert.equal(cloudRecordingOn(), true);
  });

  it("서버가 답하지 않아도 정해진 시간 안에 끝나고, 늦은 답은 다음 녹음에 쓴다", async () => {
    forgetIntake();
    let answer!: (r: Response) => void;
    globalThis.fetch = (() => new Promise<Response>((resolve) => { answer = resolve; })) as typeof fetch;
    await recordKeyAnswer(5);
    assert.equal(cloudRecordingOn(), false);
    answer(Response.json(issued.body));
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(cloudRecordingOn(), true);
  });

  it("tells a recording key from a server that turned recording off and from no answer", async () => {
    const answers: [string, () => { status: number; body: Record<string, unknown> | string }][] = [
      ["key", () => issued],
      ["no-record-key", () => ({ status: 200, body: { ok: true, enabled: false } })],
      ["no-record-key", () => ({ status: 200, body: { ...issued.body, record: false } })],
      ["no-record-key", () => ({ status: 200, body: { ok: true } })],
      ["no-record-key", () => ({ status: 404, body: { ok: false, error: "not found" } })],
      ["unanswered", () => { throw new TypeError("synthetic offline"); }],
      ["unanswered", () => ({ status: 200, body: "<html>Sign in to Wi-Fi</html>" })],
      ["unanswered", () => ({ status: 502, body: { ok: false } })],
      ["unanswered", () => ({ status: 401, body: { ok: false, error: "login" } })],
      ["unanswered", () => ({ status: 403, body: { ok: false, error: "forbidden" } })],
    ];
    for (const [want, reply] of answers) {
      forgetIntake();
      respond = reply;
      assert.equal(await recordKeyAnswer(), want, want);
    }
  });

  it("answers from a kept key without asking the server", async () => {
    forgetIntake();
    respond = () => ({ status: 200, body: { ...issued.body, record: false } });
    await refreshIntake();
    calls = [];
    assert.equal(await recordKeyAnswer(), "no-record-key");
    assert.equal(calls.length, 0);
  });

  it("a server that never answers counts as unanswered", async () => {
    forgetIntake();
    let answer!: (r: Response) => void;
    globalThis.fetch = (() => new Promise<Response>((resolve) => { answer = resolve; })) as typeof fetch;
    assert.equal(await recordKeyAnswer(5), "unanswered");
    answer(Response.json({ ok: true, enabled: false }));
  });
});

describe("intakeSender without a key", () => {
  const issued = { status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "late-key", expires_at: 4102444800, record: true } };
  const once = async <T>(fn: () => Promise<T>) => fn();
  afterEach(() => forgetIntake());

  it("waits as for a lost connection instead of refusing the part", async () => {
    forgetIntake();
    respond = () => { throw new TypeError("synthetic offline"); };
    const err = await intakeSender(once, true)("PUT", "item-1/parts/0", new Blob(["x"])).then(() => null, (e: unknown) => e);
    assert.ok(awaitingKey(err), `expected the no-key wait, got ${String(err)}`);
    assert.equal(retryable(err), true);
    assert.equal(calls.filter((c) => c.url.startsWith("https://")).length, 0, "nothing reaches the cloud without a key");
  });

  it("concurrent sends ask the server for one key and then go out with it", async () => {
    forgetIntake();
    respond = (c) => c.url === "/api/meetings/intake-key" ? issued : { status: 200, body: { ok: true } };
    const send = intakeSender(once, true);
    await Promise.all([send("PUT", "item-1/start", "{}"), send("PUT", "item-1/parts/0", new Blob(["a"])), send("GET", "item-1")]);
    assert.equal(calls.filter((c) => c.url === "/api/meetings/intake-key").length, 1);
    const cloud = calls.filter((c) => c.url.startsWith("https://"));
    assert.equal(cloud.length, 3);
    assert.ok(cloud.every((c) => c.auth === "Intake late-key"));
  });

  it("a send that waited goes out once the key arrives", async () => {
    forgetIntake();
    let up = false;
    respond = (c) => {
      if (!up) throw new TypeError("synthetic offline");
      return c.url === "/api/meetings/intake-key" ? issued : { status: 200, body: { ok: true } };
    };
    const tries: unknown[] = [];
    const retrying = async <T>(fn: () => Promise<T>): Promise<T> => {
      for (;;) {
        try { return await fn(); } catch (err) {
          tries.push(err);
          if (!retryable(err)) throw err;
          up = true;
        }
      }
    };
    await intakeSender(retrying, true)("PUT", "item-1/parts/0", new Blob(["a"]));
    assert.equal(tries.length, 1);
    assert.ok(awaitingKey(tries[0]));
    assert.equal(calls.at(-1)?.auth, "Intake late-key");
  });

  it("a sender for an upload or a keyed recording refuses at once without a key, as before", async () => {
    forgetIntake();
    respond = () => { throw new TypeError("synthetic offline"); };
    const err = await intakeSender(once)("GET", "item-1").then(() => null, (e: unknown) => e);
    assert.ok(err instanceof Error && !(err instanceof ApiError), `expected the plain refusal, got ${String(err)}`);
    assert.equal(retryable(err), false);
    assert.equal(calls.length, 0, "it does not ask the server for a key");
  });
});

describe("stored intake keys", () => {
  const NOW = 2000000000;
  const stored = { ...cfg, key: "stored-key", expiresAt: NOW + 86401, record: true };
  const storage = new Map<string, string>();
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  beforeEach(() => {
    storage.clear();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    forgetIntake();
    mock.method(Date, "now", () => NOW * 1000);
    storage.set("realminute-intake", JSON.stringify(stored));
    respond = () => { throw new TypeError("synthetic offline"); };
  });
  afterEach(() => {
    forgetIntake();
    mock.restoreAll();
    if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("loads a stored key with more than 24 hours left without minting and keeps recording enabled", async () => {
    assert.deepEqual(await ensureIntakeKey(), stored);
    assert.equal(cloudRecordingOn(), true);
    assert.equal(calls.length, 0);
  });

  it("refreshes at exactly 24 hours and retains a still usable key while offline", async () => {
    const near = { ...stored, expiresAt: NOW + 86400 };
    storage.set("realminute-intake", JSON.stringify(near));
    assert.deepEqual(await ensureIntakeKey(), near);
    assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"]);
  });

  it("rejects malformed or expired storage when the server is unavailable", async () => {
    const invalid = [
      "{", "null", "[]",
      ...[
        { url: "" }, { url: "not a URL" }, { url: "javascript:alert(1)" },
        { url: "https://user@intake.example" }, { url: "https://intake.example?query=1" },
        { url: "https://intake.example#fragment" },
        { key: "" }, { key: " " }, { key: 7 },
        { expiresAt: "4102444800" }, { expiresAt: null }, { expiresAt: 0 },
        { expiresAt: NOW - 1 }, { expiresAt: NOW }, { expiresAt: NOW + 3600 },
        { record: "true" },
      ].map((patch) => JSON.stringify({ ...stored, ...patch })),
      '{"url":"https://intake.example","key":"synthetic-key","expiresAt":1e400}',
    ];
    for (const [index, raw] of invalid.entries()) {
      forgetIntake();
      storage.set("realminute-intake", raw);
      calls = [];
      assert.equal(cachedIntake(), null, `invalid case ${index}`);
      assert.equal(await ensureIntakeKey(), null, `invalid case ${index}`);
      assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"], `invalid case ${index}`);
    }
  });

  it("force refresh replaces a fresh stored key and explicit disable clears it", async () => {
    assert.deepEqual(await ensureIntakeKey(), stored);
    respond = () => ({ status: 200, body: { ok: true, enabled: true, url: "https://intake.example/", key: "forced-key", expires_at: NOW + 30 * 86400 } });
    assert.equal((await refreshIntake())?.key, "forced-key");
    assert.equal(JSON.parse(storage.get("realminute-intake")!).key, "forced-key");
    respond = () => ({ status: 200, body: { ok: true, enabled: false } });
    assert.equal(await refreshIntake(), null);
    assert.equal(cachedIntake(), null);
    assert.equal(storage.has("realminute-intake"), false);
    assert.equal(calls.length, 2);
  });

  it("keeps the stored key through captive portal, malformed, and login rejection responses", async () => {
    assert.deepEqual(await ensureIntakeKey(), stored);
    const replies = [
      { status: 200, body: "<html>Sign in to Wi-Fi</html>" },
      { status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "", expires_at: NOW + 30 * 86400 } },
      { status: 401, body: { ok: false, error: "synthetic login required" } },
    ];
    for (const reply of replies) {
      respond = () => reply;
      assert.deepEqual(await refreshIntake(), stored);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), stored);
    }
    assert.equal(calls.length, 3);
  });

  it("an expired stored recording key still reaches 401 renewal before retry", async () => {
    const expired = { ...stored, expiresAt: NOW - 1 };
    storage.set("realminute-intake", JSON.stringify(expired));
    assert.equal(cachedIntake(), null);
    assert.deepEqual(cachedIntake(0), expired);
    respond = (c) => {
      if (c.url === "/api/meetings/intake-key") {
        return { status: 200, body: { ok: true, enabled: true, url: "https://intake.example", key: "renewed-key", expires_at: NOW + 30 * 86400 } };
      }
      return c.auth === "Intake stored-key"
        ? { status: 401, body: { ok: false, block: "intake-key" } }
        : { status: 200, body: { ok: true } };
    };
    await intakeSender(send)("PUT", "recording-1234/parts/0", new Blob(["synthetic audio"]));
    assert.deepEqual(calls.map((c) => c.auth), ["Intake stored-key", "", "Intake renewed-key"]);
    assert.equal(cachedIntake()?.key, "renewed-key");
  });

  const invalidHeaderKeys = ["synthetic\u0000key", "synthetic\u0100key", "synthetic\u{1F512}key"];

  it("mints a fresh key instead of reusing stored header-invalid keys", async () => {
    const fresh = { ...stored, key: "synthetic+opaque/._~-==", expiresAt: NOW + 30 * 86400 };
    for (const key of invalidHeaderKeys) {
      forgetIntake();
      storage.set("realminute-intake", JSON.stringify({ ...fresh, key }));
      calls = [];
      respond = () => ({ status: 200, body: {
        ok: true, enabled: true, url: fresh.url, key: fresh.key, expires_at: fresh.expiresAt, record: true,
      } });
      assert.equal(cachedIntake(), null);
      assert.equal(cachedIntake(0), null);
      assert.equal(cloudRecordingOn(), false);
      assert.deepEqual(await ensureIntakeKey(), fresh);
      assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"]);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), fresh);
      assert.equal(cloudRecordingOn(), true);
    }
  });

  it("keeps usable cache when the server returns header-invalid keys", async () => {
    assert.deepEqual(await ensureIntakeKey(), stored);
    for (const key of invalidHeaderKeys) {
      respond = () => ({ status: 200, body: {
        ok: true, enabled: true, url: stored.url, key, expires_at: NOW + 30 * 86400, record: true,
      } });
      assert.deepEqual(await refreshIntake(), stored);
      assert.deepEqual(cachedIntake(), stored);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), stored);
    }
    assert.deepEqual(calls.map((c) => c.url), invalidHeaderKeys.map(() => "/api/meetings/intake-key"));
  });

  it("preserves opaque header-valid keys without imposing a token format", async () => {
    for (const key of ["synthetic+opaque/._~-==", "synthetic-\u00e9-key"]) {
      forgetIntake();
      calls = [];
      const opaque = { ...stored, key };
      storage.set("realminute-intake", JSON.stringify(opaque));
      assert.deepEqual(await ensureIntakeKey(), opaque);
      assert.equal(calls.length, 0);
      respond = () => ({ status: 200, body: {
        ok: true, enabled: true, url: opaque.url, key, expires_at: opaque.expiresAt, record: true,
      } });
      assert.deepEqual(await refreshIntake(), opaque);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), opaque);
      assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"]);
    }
  });

  const controlHeaderKeys = [
    ...Array.from({ length: 32 }, (_, code) => `synthetic${String.fromCharCode(code)}key`),
    "synthetic\u007fkey",
  ];

  it("rejects every stored C0 or DEL key offline and mints a replacement online", async () => {
    const fresh = { ...stored, key: "synthetic+opaque/._~-==", expiresAt: NOW + 30 * 86400 };
    for (const [index, key] of controlHeaderKeys.entries()) {
      forgetIntake();
      storage.set("realminute-intake", JSON.stringify({ ...fresh, key }));
      calls = [];
      respond = () => { throw new TypeError("synthetic offline"); };
      assert.equal(cachedIntake(), null, `control case ${index}`);
      assert.equal(cachedIntake(0), null, `control case ${index}`);
      assert.equal(cloudRecordingOn(), false, `control case ${index}`);
      assert.equal(await ensureIntakeKey(), null, `control case ${index}`);
      assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"]);
      calls = [];
      respond = () => ({ status: 200, body: {
        ok: true, enabled: true, url: fresh.url, key: fresh.key, expires_at: fresh.expiresAt, record: true,
      } });
      assert.deepEqual(await ensureIntakeKey(), fresh, `control case ${index}`);
      assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/intake-key"]);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), fresh);
      assert.equal(cloudRecordingOn(), true, `control case ${index}`);
    }
  });

  it("keeps usable cache when a server key contains any C0 or DEL character", async () => {
    assert.deepEqual(await ensureIntakeKey(), stored);
    assert.equal(calls.length, 0);
    for (const [index, key] of controlHeaderKeys.entries()) {
      respond = () => ({ status: 200, body: {
        ok: true, enabled: true, url: stored.url, key, expires_at: NOW + 30 * 86400, record: true,
      } });
      assert.deepEqual(await refreshIntake(), stored, `control case ${index}`);
      assert.deepEqual(cachedIntake(), stored, `control case ${index}`);
      assert.deepEqual(JSON.parse(storage.get("realminute-intake")!), stored);
    }
    assert.deepEqual(calls.map((c) => c.url), controlHeaderKeys.map(() => "/api/meetings/intake-key"));
  });
});

describe("cloudParts", () => {
  const held = async (body: Record<string, unknown>) => {
    const got = await cloudParts((async () => ({ ok: true, ...body })) as unknown as IntakeSender, "item-1234");
    return got && { seqs: [...got.seqs].sort((a, b) => a - b), top: got.top, bytes: got.bytes };
  };

  it("returns the parts, the count up to the highest one and the bytes, with or without a hole", async () => {
    assert.deepEqual(await held({ parts: [0, 1, 2, 3, 4], bytes: 510, sealed: false }), { seqs: [0, 1, 2, 3, 4], top: 5, bytes: 510 });
    assert.deepEqual(await held({ parts: [2, 0, 1], bytes: 30, sealed: false }), { seqs: [0, 1, 2], top: 3, bytes: 30 });
    assert.deepEqual(await held({ parts: [0, 2, 3], bytes: 300 }), { seqs: [0, 2, 3], top: 4, bytes: 300 });
    assert.deepEqual(await held({ parts: [1], bytes: 100 }), { seqs: [1], top: 2, bytes: 100 });
  });

  it("returns null for an empty cloud or a missing byte total", async () => {
    assert.equal(await held({ parts: [], bytes: 0 }), null);
    assert.equal(await held({ parts: [0, 1] }), null);
    assert.equal(await held({ sealed: false }), null);
  });
});

describe("declaring parts no copy holds", () => {
  it("lists up to the list limit and switches to the server's bitmap above it", () => {
    assert.deepEqual(unrecoverableFields([1, 4]), { unrecoverable_chunks: [1, 4] });
    const most = Array.from({ length: UNRECOVERABLE_LIST_MAX }, (_, i) => i);
    assert.deepEqual(unrecoverableFields(most), { unrecoverable_chunks: most });
    const many = Array.from({ length: UNRECOVERABLE_LIST_MAX + 1 }, (_, i) => i * 2);
    const bits = Uint8Array.from(atob(String(unrecoverableFields(many).unrecoverable_bitmap)), (c) => c.charCodeAt(0));
    const decoded = [...bits].flatMap((byte, i) => [0, 1, 2, 3, 4, 5, 6, 7].filter((b) => byte & (1 << b)).map((b) => i * 8 + b));
    assert.deepEqual(decoded, many);
  });

  it("puts the declaration beside the count in the seal, and nothing when no part is lost", async () => {
    const bodies: Record<string, unknown>[] = [];
    const send: IntakeSender = async (_m: string, _p: string, body?: BodyInit) => { bodies.push(JSON.parse(String(body))); return { ok: true }; };
    const meta = { after: "stop" as const, produced: 3, duration_seconds: 3, start: {} };
    await sealRecordingItem(send, "item-1234", 20, meta, [1]);
    await sealRecordingItem(send, "item-1234", 30, meta);
    assert.deepEqual(bodies.map((b) => [b.parts, b.bytes, b.unrecoverable_chunks]), [[3, 20, [1]], [3, 30, undefined]]);
  });
});

describe("a recording that started without a key", () => {
  const recordKey = { ok: true, enabled: true, url: "https://intake.example", key: "record-key", expires_at: 4102444800, record: true };
  const plainKey = { ...recordKey, key: "plain-key", record: false };
  const once = async <T>(fn: () => Promise<T>) => fn();
  const storage = new Map<string, string>();
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  beforeEach(() => {
    storage.clear();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    forgetIntake();
  });
  afterEach(() => {
    forgetIntake();
    if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("knows cloud recording exists only after the server last gave a recording key", async () => {
    assert.equal(cloudIntakeKnown(), false);
    respond = () => ({ status: 200, body: recordKey });
    await refreshIntake();
    assert.equal(cloudIntakeKnown(), true);
    forgetIntake();
    assert.equal(cloudIntakeKnown(), true, "logging out does not forget that the deployment records to the cloud");
    respond = () => ({ status: 200, body: plainKey });
    await refreshIntake();
    assert.equal(cloudIntakeKnown(), false);
    respond = () => ({ status: 200, body: recordKey });
    await refreshIntake();
    respond = () => ({ status: 200, body: { ok: true, enabled: false } });
    await refreshIntake();
    assert.equal(cloudIntakeKnown(), false);
  });

  for (const [name, reply] of [
    ["intake turned off", { ok: true, enabled: false }],
    ["a key without recording", plainKey],
    ["no key in the answer", { ok: true }],
  ] as const) {
    it(`stops waiting with a refusal when the server answers ${name}`, async () => {
      respond = (c) => c.url === "/api/meetings/intake-key" ? { status: 200, body: reply } : { status: 200, body: { ok: true } };
      const err = await intakeSender(once, true)("PUT", "item-1/parts/0", new Blob(["a"])).then(() => null, (e: unknown) => e);
      assert.ok(err instanceof ApiError && err.data.block === "intake-off", `expected intake-off, got ${String(err)}`);
      assert.equal(retryable(err), false);
      assert.equal(calls.filter((c) => c.url.startsWith("https://")).length, 0, "nothing reaches the cloud");
    });
  }

  it("does not send with a key kept on the device that cannot record", async () => {
    respond = () => ({ status: 200, body: plainKey });
    await refreshIntake();
    calls = [];
    respond = (c) => { if (c.url === "/api/meetings/intake-key") throw new TypeError("synthetic offline"); return { status: 200, body: { ok: true } }; };
    const err = await intakeSender(once, true)("GET", "item-1").then(() => null, (e: unknown) => e);
    assert.ok(err instanceof ApiError && err.data.block === "intake-off", `expected intake-off, got ${String(err)}`);
    assert.equal(calls.filter((c) => c.url.startsWith("https://")).length, 0);
  });

  it("sends once the server gives a recording key", async () => {
    respond = (c) => c.url === "/api/meetings/intake-key" ? { status: 200, body: recordKey } : { status: 200, body: { ok: true } };
    await intakeSender(once, true)("PUT", "item-1/start", "{}");
    assert.equal(calls.at(-1)?.auth, "Intake record-key");
  });

  it("a recording that started with a key keeps the key it has", async () => {
    respond = () => ({ status: 200, body: plainKey });
    await refreshIntake();
    calls = [];
    respond = () => ({ status: 200, body: { ok: true } });
    await intakeSender(once)("PUT", "item-1/parts/0", new Blob(["a"]));
    assert.deepEqual(calls.map((c) => c.auth), ["Intake plain-key"]);
  });
});

describe("a key request that never answers", () => {
  const recordKey = { ok: true, enabled: true, url: "https://intake.example", key: "after-hang", expires_at: 4102444800, record: true };
  const settled = (p: Promise<unknown>) => Promise.race([p.then(() => "settled", () => "settled"), new Promise((r) => setImmediate(() => r("hung")))]);
  const flush = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
  let keyRequests = 0;
  beforeEach(() => {
    forgetIntake();
    keyRequests = 0;
    mock.timers.enable({ apis: ["setTimeout"] });
  });
  afterEach(() => { mock.timers.reset(); forgetIntake(); });
  const hangKeyRequests = (afterHang: () => Response, cloud: () => Response = () => Response.json({ ok: true })) => {
    globalThis.fetch = ((url: string, init: RequestInit = {}) => {
      if (String(url) !== "/api/meetings/intake-key") return Promise.resolve(cloud());
      keyRequests++;
      if (keyRequests > 1) return Promise.resolve(afterHang());
      return new Promise<Response>((_, reject) => init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
    }) as typeof fetch;
  };

  it("gives up on the hung request so the next one goes out", async () => {
    hangKeyRequests(() => Response.json(recordKey));
    const first = refreshIntake();
    await flush();
    mock.timers.tick(INTAKE_KEY_FETCH_TIMEOUT_MS);
    assert.equal(await settled(first), "settled");
    assert.equal((await refreshIntake())?.key, "after-hang");
    assert.equal(keyRequests, 2);
  });

  it("a keyed sender's expired-key retry does not hang on it", async (t) => {
    hangKeyRequests(() => Response.json(recordKey), () => Response.json({ ok: false, block: "intake-key" }, { status: 401 }));
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
    const kept = JSON.stringify({ url: "https://intake.example", key: "kept-key", expiresAt: 4102444800, record: true });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => (key === "realminute-intake" ? kept : null), setItem: () => {}, removeItem: () => {},
    } });
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor);
      else Reflect.deleteProperty(globalThis, "localStorage");
    });
    const sent = intakeSender(async (fn) => fn())("PUT", "item-1/parts/0", new Blob(["a"])).then(() => null, (e: unknown) => e);
    await flush();
    assert.equal(keyRequests, 1, "the expired key sends one key request, which hangs");
    mock.timers.tick(INTAKE_KEY_FETCH_TIMEOUT_MS);
    assert.equal(await settled(sent), "settled");
    const err = await sent;
    assert.ok(err instanceof ApiError && err.status === 401, `expected the 401 to come back for a retry, got ${String(err)}`);
  });
});
