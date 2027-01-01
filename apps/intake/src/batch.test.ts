import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { type Bucket, type Env } from "./index.ts";
import { mintKey } from "./token.ts";

// R2 동작 수를 센다(무료 요금제 하위 요청 50개 제한 점검). 목록은 limit이 없으면 3개씩 돌려준다.
class CountingBucket implements Bucket {
  objects = new Map<string, Uint8Array>();
  ops = 0;
  async put(key: string, value: ArrayBuffer | string) {
    this.ops++;
    this.objects.set(key, typeof value === "string" ? new TextEncoder().encode(value) : new Uint8Array(value));
  }
  async get(key: string) {
    this.ops++;
    const v = this.objects.get(key);
    if (!v) return null;
    return { arrayBuffer: async () => v.slice().buffer, text: async () => new TextDecoder().decode(v) };
  }
  async head(key: string) {
    this.ops++;
    const v = this.objects.get(key);
    return v ? { size: v.byteLength } : null;
  }
  async list({ prefix, cursor, startAfter, limit }: { prefix: string; cursor?: string; startAfter?: string; limit?: number }) {
    this.ops++;
    // 진짜 R2처럼 cursor 안에 startAfter를 담는다.
    const [from, after] = cursor ? [Number(cursor.split(":")[0]), cursor.slice(cursor.indexOf(":") + 1)] : [0, startAfter ?? ""];
    const keys = [...this.objects.keys()].filter((k) => k.startsWith(prefix) && (!after || k > after)).sort();
    const start = from;
    const size = limit ?? 3;  // 진짜 R2처럼 limit만큼 한 번에 돌려준다
    return {
      objects: keys.slice(start, start + size).map((key) => ({ key, size: this.objects.get(key)!.byteLength })),
      truncated: start + size < keys.length, cursor: `${start + size}:${after}`,
    };
  }
  async delete(keys: string | string[]) {
    this.ops++;
    for (const k of Array.isArray(keys) ? keys : [keys]) this.objects.delete(k);
  }
}

const SECRET = "test-secret";
const ID = "a1b2c3d4-e5f6";
const env = (): Env & { INTAKE: CountingBucket } =>
  ({ INTAKE: new CountingBucket(), INTAKE_KEY_SECRET: SECRET, PULL_TOKEN: "pull-token", PART_MAX_BYTES: "1024" });
const later = () => Math.floor(Date.now() / 1000) + 3600;

function frame(records: [number, string | Uint8Array][]): Uint8Array {
  const datas = records.map(([, d]) => (typeof d === "string" ? new TextEncoder().encode(d) : d));
  const out = new Uint8Array(datas.reduce((n, d) => n + 8 + d.length, 0));
  const view = new DataView(out.buffer);
  let at = 0;
  records.forEach(([seq], i) => {
    view.setUint32(at, seq); view.setUint32(at + 4, datas[i].length);
    out.set(datas[i], at + 8); at += 8 + datas[i].length;
  });
  return out;
}
function unframe(buf: Uint8Array): [number, string][] {
  const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const out: [number, string][] = [];
  for (let at = 0; at < buf.length;) {
    const seq = view.getUint32(at), len = view.getUint32(at + 4);
    out.push([seq, new TextDecoder().decode(buf.subarray(at + 8, at + 8 + len))]); at += 8 + len;
  }
  return out;
}

async function call(e: Env, method: string, path: string, opts: { key?: string; body?: BodyInit; pull?: boolean } = {}) {
  const headers: Record<string, string> = {};
  if (opts.key) headers.Authorization = `Intake ${opts.key}`;
  if (opts.pull) headers.Authorization = "Bearer pull-token";
  const resp = await worker.fetch(new Request(`https://intake.example${path}`, { method, headers, body: opts.body }), e);
  const type = resp.headers.get("Content-Type") || "";
  const body: any = type.includes("json") ? await resp.json() : new Uint8Array(await resp.arrayBuffer());
  return { resp, body };
}

test("batch put stores each record as its own part and old paths still work", async () => {
  const e = env(), key = await mintKey(SECRET, "user@example.com", later());
  const url = `/intake/v1/items/${ID}/parts`;
  assert.equal((await call(e, "PUT", url, { body: frame([[0, "a"]]) })).resp.status, 401);
  const ok = await call(e, "PUT", url, { key, body: frame([[0, "aa"], [1, "bbb"], [5, "c"]]) });
  assert.equal(ok.resp.status, 200);
  assert.deepEqual(ok.body, { ok: true, parts: [{ seq: 0, bytes: 2 }, { seq: 1, bytes: 3 }, { seq: 5, bytes: 1 }] });
  assert.equal(new TextDecoder().decode(e.INTAKE.objects.get(`items/${ID}/p/000005`)), "c");
  assert.equal(new TextDecoder().decode(e.INTAKE.objects.get(`items/${ID}/owner`)), "user@example.com");
  // 낱개 올리기와 상태 보기는 그대로
  assert.equal((await call(e, "PUT", `${url}/2`, { key, body: "dd" })).resp.status, 200);
  assert.deepEqual((await call(e, "GET", `/intake/v1/items/${ID}`, { key })).body.parts, [0, 1, 2, 5]);
  // 다른 사람은 이어 보낼 수 없다
  const other = await mintKey(SECRET, "other@example.com", later());
  assert.equal((await call(e, "PUT", url, { key: other, body: frame([[9, "x"]]) })).resp.status, 403);
});

test("batch put rejects bad frames, big parts, too many parts and sealed items", async () => {
  const e = env(), key = await mintKey(SECRET, "user@example.com", later());
  const url = `/intake/v1/items/${ID}/parts`;
  const put = (body: Uint8Array) => call(e, "PUT", url, { key, body });
  assert.equal((await put(new Uint8Array())).resp.status, 400);
  assert.equal((await put(frame([[0, "abc"]]).subarray(0, 9))).resp.status, 400);   // 잘린 묶음
  assert.equal((await put(frame([[0, ""]]))).resp.status, 400);                       // 빈 조각
  assert.equal((await put(frame([[100000, "x"]]))).resp.status, 400);                 // 번호 범위
  assert.equal((await put(frame([[0, new Uint8Array(1025)]]))).resp.status, 413);     // 조각 상한
  const many = Array.from({ length: 31 }, (_, i) => [i, "x"] as [number, string]);
  assert.equal((await put(frame(many))).resp.status, 413);
  const big = Array.from({ length: 5 }, (_, i) => [i, new Uint8Array(1024)] as [number, Uint8Array]);
  assert.equal((await put(frame(big))).resp.status, 200);
  // 본문 전체 상한(4 MiB)
  const huge = Array.from({ length: 5 }, (_, i) => [i, new Uint8Array(1024)] as [number, Uint8Array]);
  const e2 = { ...e, PART_MAX_BYTES: String(2 * 1024 * 1024) };
  const over = Array.from({ length: 3 }, (_, i) => [i, new Uint8Array(1.5 * 1024 * 1024)] as [number, Uint8Array]);
  assert.equal((await call(e2, "PUT", url, { key, body: frame(over) })).resp.status, 413);
  assert.equal(huge.length, 5);
  // 봉인 뒤에는 받지 않는다
  e.INTAKE.objects.set(`items/${ID}/seal.json`, new TextEncoder().encode("{}"));
  assert.equal((await put(frame([[9, "x"]]))).resp.status, 409);
});

test("batch put stays inside the free-plan subrequest budget", async () => {
  const e = env(), key = await mintKey(SECRET, "user@example.com", later());
  const recs = Array.from({ length: 30 }, (_, i) => [i, "x"] as [number, string]);
  await call(e, "PUT", `/intake/v1/items/${ID}/parts`, { key, body: frame(recs) });
  assert.ok(e.INTAKE.ops <= 40, `ops ${e.INTAKE.ops}`);
});

test("parts-data returns parts after N in order with a count header, within the budget", async () => {
  const e = env(), key = await mintKey(SECRET, "user@example.com", later());
  for (let i = 0; i < 10; i++) await call(e, "PUT", `/intake/v1/items/${ID}/parts/${i}`, { key, body: `p${i}` });
  const path = (q: string) => `/intake/v1/pull/${ID}/parts-data${q}`;
  assert.equal((await call(e, "GET", path(""))).resp.status, 401);
  const all = await call(e, "GET", path(""), { pull: true });
  assert.equal(all.resp.headers.get("Content-Type"), "application/x-realminute-parts");
  assert.equal(all.resp.headers.get("X-Parts-Count"), "10");
  assert.deepEqual(unframe(all.body).map((r) => r[0]), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  const part = await call(e, "GET", path("?after=3&max=4"), { pull: true });
  assert.deepEqual(unframe(part.body), [[4, "p4"], [5, "p5"], [6, "p6"], [7, "p7"]]);
  assert.equal(part.resp.headers.get("X-Parts-Count"), "4");
  const none = await call(e, "GET", path("?after=9"), { pull: true });
  assert.equal(none.resp.headers.get("X-Parts-Count"), "0");
  assert.equal((await call(e, "GET", path("?after=x"), { pull: true })).resp.status, 400);
  // max는 40을 넘지 못한다
  for (let i = 10; i < 60; i++) e.INTAKE.objects.set(`items/${ID}/p/${String(i).padStart(6, "0")}`, new TextEncoder().encode("z"));
  e.INTAKE.ops = 0;
  const capped = await call(e, "GET", path("?max=500"), { pull: true });
  assert.equal(capped.resp.headers.get("X-Parts-Count"), "40");
  assert.ok(e.INTAKE.ops <= 45, `ops ${e.INTAKE.ops}`);
});

test("parts-data stops at the byte cap", async () => {
  const e = env();
  const chunk = new Uint8Array(1024 * 1024);
  for (let i = 0; i < 6; i++) e.INTAKE.objects.set(`items/${ID}/p/${String(i).padStart(6, "0")}`, chunk);
  const r = await call(e, "GET", `/intake/v1/pull/${ID}/parts-data`, { pull: true });
  assert.equal(r.resp.headers.get("X-Parts-Count"), "4");
});
