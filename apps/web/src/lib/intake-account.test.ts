import { it } from "node:test";
import assert from "node:assert/strict";
import { setPageAccount } from "./csrf.ts";
import { cachedIntake, refreshIntake, sendViaIntake } from "./intake.ts";

it("does not reuse an intake key fetched by another account", async () => {
  const stored = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => stored.set(key, value),
    removeItem: (key: string) => stored.delete(key),
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    getElementById: () => ({ dataset: { userId: "b@example.com" } }),
  } });
  const key = { url: "https://intake.example", key: "key-of-a", expiresAt: 4102444800, record: true };

  stored.set("realminute-intake", JSON.stringify({ ...key, user: "a@example.com" }));
  assert.equal(cachedIntake(), null);

  globalThis.fetch = (async () => Response.json({
    ok: true, enabled: true, url: key.url, key: "key-of-b", expires_at: key.expiresAt, record: true,
  })) as typeof fetch;
  assert.equal((await refreshIntake())?.key, "key-of-b");
  assert.equal(JSON.parse(stored.get("realminute-intake")!).user, "b@example.com");
});

it("sends nothing to the cloud until the page account is confirmed", async () => {
  const cfg = { url: "https://intake.example", key: "key-of-b", expiresAt: 4102444800, user: "b@example.com" };
  const sent: string[] = [];
  globalThis.fetch = (async (url: string) => {
    sent.push(url);
    return Response.json({ ok: true, sealed: true });
  }) as typeof fetch;
  const send = () => sendViaIntake(cfg, "demo-item", new Blob(["synthetic audio"]), { kind: "upload", upload_query: "", mime_type: "audio/webm", steps: [] }, (fn) => fn());
  setPageAccount("rejected");
  await assert.rejects(send(), { status: 401 });
  setPageAccount("checking");
  const waiting = send();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(sent, []);
  setPageAccount("confirmed");
  await waiting;
  assert.equal(sent.length, 1);
});
