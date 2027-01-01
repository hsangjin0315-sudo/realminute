// 클라우드 녹음 조각 묶음 보내기 시험: 본문 형식과 옛 접수(405)로 물러나기.
import { describe, it, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { bundleUnsupported, encodeParts, intakeSender, putRecordingParts, putRecordingPart, refreshIntake } from "./intake.ts";

type Call = { method: string; url: string; headers: Record<string, string>; body: Blob | null };
let calls: Call[] = [];
let status = 200;
let reply: Record<string, unknown> = { ok: true, parts: [] };

beforeEach(async () => {
  calls = [];
  status = 200;
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    if (String(url).endsWith("/api/meetings/intake-key")) {
      return new Response(JSON.stringify({ ok: true, enabled: true, url: "https://intake.example", key: "k1", expires_at: 4102444800, record: true }),
        { status: 200, headers: { "Content-Type": "application/json" } });
    }
    calls.push({ method: init.method ?? "GET", url: String(url), headers: init.headers as Record<string, string>, body: init.body as Blob });
    return new Response(JSON.stringify(reply), { status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  await refreshIntake();
});

const direct = async <T>(fn: () => Promise<T>) => fn();
const items = [
  { seq: 7, blob: new Blob([new Uint8Array([1, 2, 3])]) },
  { seq: 9, blob: new Blob([new Uint8Array([4])]) },
];

describe("encodeParts", () => {
  it("조각마다 seq(4바이트)·길이(4바이트) 뒤에 바이트를 big-endian으로 잇는다", async () => {
    const bytes = new Uint8Array(await encodeParts(items).arrayBuffer());
    assert.deepEqual([...bytes], [0, 0, 0, 7, 0, 0, 0, 3, 1, 2, 3, 0, 0, 0, 9, 0, 0, 0, 1, 4]);
  });
  it("큰 seq도 u32로 쓴다", async () => {
    const bytes = new Uint8Array(await encodeParts([{ seq: 0x01020304, blob: new Blob([]) }]).arrayBuffer());
    assert.deepEqual([...bytes], [1, 2, 3, 4, 0, 0, 0, 0]);
  });
});

describe("putRecordingParts", () => {
  it("seq 없는 /parts 주소로 열쇠와 묶음 형식 헤더를 달아 PUT한다", async () => {
    reply = { ok: true, parts: [{ seq: 7, bytes: 3 }, { seq: 9, bytes: 1 }] };
    const out = await putRecordingParts(intakeSender(direct), "item-1", items);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].method, "PUT");
    assert.equal(calls[0].url, "https://intake.example/intake/v1/items/item-1/parts");
    assert.equal(calls[0].headers.Authorization, "Intake k1");
    assert.equal(calls[0].headers["Content-Type"], "application/x-realminute-parts");
    assert.equal(calls[0].body?.size, 20);
    assert.deepEqual(out.parts, reply.parts);
  });
  it("단일 조각 보내기는 그대로 /parts/<seq>다", async () => {
    await putRecordingPart(intakeSender(direct), "item-1", 4, items[0].blob);
    assert.equal(calls[0].url, "https://intake.example/intake/v1/items/item-1/parts/4");
    assert.equal(calls[0].headers["Content-Type"], undefined);
  });
  it("옛 접수의 405(method)·404는 묶음 미지원으로 알아본다", async () => {
    status = 405;
    reply = { ok: false, block: "method", error: "method not allowed" };
    await assert.rejects(putRecordingParts(intakeSender(direct), "item-1", items), (err) => bundleUnsupported(err));
    status = 404;
    reply = { ok: false, block: "not-found" };
    await assert.rejects(putRecordingParts(intakeSender(direct), "item-1", items), (err) => bundleUnsupported(err));
  });
  it("그 밖의 거절(409 등)은 미지원이 아니다", async () => {
    status = 409;
    reply = { ok: false, block: "sealed", error: "sealed" };
    await assert.rejects(putRecordingParts(intakeSender(direct), "item-1", items), (err) => !bundleUnsupported(err));
  });
});
