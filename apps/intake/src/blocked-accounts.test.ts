import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { type Bucket, type Env } from "./index.ts";
import { mintKey } from "./token.ts";

class MemoryBucket implements Bucket {
  objects = new Map<string, Uint8Array>();
  async put(key: string, value: ArrayBuffer | string) {
    this.objects.set(key, typeof value === "string" ? new TextEncoder().encode(value) : new Uint8Array(value));
  }
  async get(key: string) {
    const v = this.objects.get(key);
    return v ? { arrayBuffer: async () => v.slice().buffer, text: async () => new TextDecoder().decode(v) } : null;
  }
  async head(key: string) {
    const v = this.objects.get(key);
    return v ? { size: v.byteLength } : null;
  }
  async list({ prefix }: { prefix: string }) {
    const keys = [...this.objects.keys()].filter((k) => k.startsWith(prefix)).sort();
    return { objects: keys.map((key) => ({ key, size: this.objects.get(key)!.byteLength })), truncated: false };
  }
  async delete(keys: string | string[]) {
    for (const k of [keys].flat()) this.objects.delete(k);
  }
}

const ID = "a1b2c3d4-e5f6";

async function setup() {
  const bucket = new MemoryBucket();
  const env: Env = { INTAKE: bucket, INTAKE_KEY_SECRET: "secret", PULL_TOKEN: "pull-token" };
  const exp = Math.floor(Date.now() / 1000) + 3600;
  const key = await mintKey("secret", "user-1", exp), other = await mintKey("secret", "user-2", exp);
  const call = async (method: string, path: string, auth: string, body?: string) => {
    const resp = await worker.fetch(new Request(`https://intake.example/intake/v1/${path}`,
      { method, headers: { Authorization: auth }, body }), env);
    const type = resp.headers.get("Content-Type") || "";
    return { status: resp.status, body: type.includes("json") ? await resp.json() as any : null };
  };
  const device = (method: string, path: string, k = key, body?: string) => call(method, path, `Intake ${k}`, body);
  const send = (version: unknown, blocked: unknown) =>
    call("PUT", "pull/blocked-accounts", "Bearer pull-token", JSON.stringify({ version, blocked }));
  return { bucket, device, send, call, key, other };
}

test("a blocked account is refused on every device path and nothing stored is removed", async () => {
  const { bucket, device, send, call, other } = await setup();
  assert.equal((await device("PUT", `items/${ID}/parts/0`, undefined, "audio")).status, 200);
  const stored = [...bucket.objects.keys()];
  assert.equal((await send(10, ["user-1"])).status, 200);
  for (const [method, path, body] of [["GET", `items/${ID}`], ["PUT", `items/${ID}/parts/1`, "audio"],
    ["PUT", `items/${ID}/start`, "{}"], ["POST", `items/${ID}/seal`, "{}"]] as const) {
    const refused = await device(method, path, undefined, body);
    assert.deepEqual([refused.status, refused.body.block], [401, "intake-key"], path);
  }
  assert.equal((await device("GET", "items/b1b2c3d4-e5f6", other)).status, 200);
  assert.deepEqual([...bucket.objects.keys()].filter((k) => k !== "blocked-accounts"), stored);
  assert.equal((await call("GET", `pull/${ID}/parts`, "Bearer pull-token")).body.parts.length, 1);
});

test("reactivation lifts the block and a list read earlier cannot undo a later one", async () => {
  const { device, send } = await setup();
  const status = async () => (await device("GET", `items/${ID}`)).status;
  await send(10, ["user-1"]);
  await send(20, []);
  assert.equal(await status(), 200);
  assert.deepEqual((await send(10, ["user-1"])).body, { ok: true, stale: true });
  assert.equal(await status(), 200);
  await send(30, ["user-1"]);
  assert.equal((await send(20, [])).body.stale, true);
  assert.equal(await status(), 401);
});

test("no list means nobody is blocked, and only the puller may send a well-formed one", async () => {
  const { bucket, device, send, call, key } = await setup();
  assert.equal((await send(5, [])).status, 200);
  assert.equal(bucket.objects.size, 0);
  assert.equal((await device("GET", `items/${ID}`)).status, 200);
  const sent = JSON.stringify({ version: 9, blocked: ["user-2"] });
  assert.equal((await call("PUT", "pull/blocked-accounts", `Intake ${key}`, sent)).status, 401);
  for (const [version, blocked] of [["9", []], [9, "user-1"], [9, [1]], [9, [""]], [1.5, []]]) {
    assert.equal((await send(version, blocked)).status, 400, JSON.stringify([version, blocked]));
  }
});
