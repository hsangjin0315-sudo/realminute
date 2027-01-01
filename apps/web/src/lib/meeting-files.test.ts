import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { forgetIntake } from "./intake.ts";
import { LANDING_WAIT_MS, putMeetingFiles } from "./meeting-files.ts";

type Call = { method: string; url: string; body: unknown };
let calls: Call[] = [];
let status: (id: string) => Record<string, unknown>;
const storage = new Map<string, string>();
const descriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage");

beforeEach(() => {
  calls = [];
  storage.clear();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
    removeItem: (key: string) => storage.delete(key),
  } });
  forgetIntake();
  status = () => ({ ok: true, parts: [], sealed: false });
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    const c = { method: init.method ?? "GET", url: String(url), body };
    calls.push(c);
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200, headers: { "Content-Type": "application/json" } });
    if (c.url.startsWith("/api/meetings/photo?")) return json({ ok: true, photos: ["001.jpg"] });
    if (c.method === "GET" && c.url.includes("/intake/v1/items/")) return json(status(c.url.split("/").pop()!));
    return json({ ok: true });
  }) as typeof fetch;
});

afterEach(() => {
  forgetIntake();
  mock.restoreAll();
  if (descriptor) Object.defineProperty(globalThis, "localStorage", descriptor);
  else Reflect.deleteProperty(globalThis, "localStorage");
});

const withKey = () => storage.set("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800 }));
const photo = new File([new Uint8Array(10).fill(1)], "site.jpg", { type: "image/jpeg" });
const agenda = new File([new Uint8Array(10).fill(2)], "agenda.pdf", { type: "application/pdf" });
const seals = () => calls.filter((c) => c.url.endsWith("/seal")).map((c) => (c.body as { meta: Record<string, unknown> }).meta);

describe("putMeetingFiles", () => {
  it("sends straight to the meeting server when this device has no intake key", async () => {
    const r = await putMeetingFiles("photo", { sid: "s-demo" }, [photo]);
    assert.deepEqual(r, { list: ["001.jpg"], landed: 1, failed: [], held: [] });
    assert.deepEqual(calls.map((c) => c.url), ["/api/meetings/photo?session_id=s-demo&filename=site.jpg"]);
  });

  it("sends through the cloud when a key exists and waits until the server puts it in the meeting", async () => {
    withKey();
    status = () => (seals().length ? { ok: true, sealed: true, done: true, session_id: "s-demo" } : { ok: true, parts: [], sealed: false });
    const r = await putMeetingFiles("attachment", { sid: "s-demo" }, [agenda]);
    assert.deepEqual(r, { list: null, landed: 1, failed: [], held: [] });
    assert.equal(calls.filter((c) => c.url.startsWith("/api/")).length, 0, "nothing goes to the meeting server directly");
    assert.deepEqual(seals(), [{ kind: "attachment", filename: "agenda.pdf", mime_type: "application/pdf", session_id: "s-demo" }]);
  });

  it("points a cloud recording's files at its intake item and shows the server's refusal", async () => {
    withKey();
    status = () => (seals().length ? { ok: true, sealed: true, failure: "한 번에 올릴 수 있는 파일은 최대 10개입니다." } : { ok: true, parts: [], sealed: false });
    const r = await putMeetingFiles("photo", { item: "rec-0001-demo" }, [photo]);
    assert.deepEqual(seals().map((m) => [m.item, m.session_id]), [["rec-0001-demo", undefined]]);
    assert.deepEqual(r.failed, ["site.jpg: 한 번에 올릴 수 있는 파일은 최대 10개입니다."]);
    assert.equal(r.landed, 0);
  });

  it("reports files the cloud holds when the server has not taken them in time", async () => {
    withKey();
    const start = Date.now();
    let polls = 0;
    status = () => {
      if (seals().length) polls += 1;
      return { ok: true, sealed: seals().length > 0 };
    };
    mock.method(Date, "now", () => start + (polls ? LANDING_WAIT_MS + 1 : 0));
    const r = await putMeetingFiles("photo", { sid: "s-demo" }, [photo]);
    assert.deepEqual(r, { list: null, landed: 0, failed: [], held: ["site.jpg"] });
  });

  it("refuses a cloud recording target without a key instead of sending it anywhere", async () => {
    await assert.rejects(putMeetingFiles("photo", { item: "rec-0001-demo" }, [photo]));
    assert.deepEqual(calls, []);
  });
});
