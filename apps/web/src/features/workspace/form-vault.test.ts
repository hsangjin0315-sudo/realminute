import { test } from "node:test";
import assert from "node:assert/strict";
import { vault, owner, savedListMessage } from "./form-vault.ts";

const a = "a".repeat(64),
  b = "b".repeat(64);
const secret = "synthetic example phrase";
const device = () => {
  const data = new Map<string, string>();
  return {
    keys: () => Array.from(data.keys()),
    read: (key: string) => data.get(key),
    write: (key: string, value: string) => data.set(key, value),
    data,
  };
};
test("public, anonymous, stale and offline sessions cannot persist or enumerate forms", async () => {
  const store = device();
  for (const principal of ["", "unknown", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"]) {
    await assert.rejects(owner(async () => principal));
  }
  const session = vault(
    store,
    async () => a,
    () => true,
  );
  await assert.rejects(session.put("secret", secret));
  assert.deepEqual(await session.list(), []);
  assert.equal(store.data.size, 0);
  await assert.rejects(
    owner(async () => {
      throw Error("offline");
    }),
  );
});
test("account change, logout, restart, copied key and wrong passphrase", async () => {
  const store = device();
  let account = a;
  const login = () =>
    vault(
      store,
      async () => account,
      () => true,
    );
  const first = login();
  await first.unlock();
  const id = await first.put("가상 양식", secret);
  assert.ok(!JSON.stringify([...store.data]).includes("가상 양식"));
  account = b;
  await assert.rejects(first.get(id, secret));
  const other = login();
  await other.unlock();
  assert.deepEqual(await other.list(), []);
  await assert.rejects(other.get(id, secret));
  account = a;
  const restarted = login();
  await assert.rejects(restarted.get(id, secret));
  await restarted.unlock();
  assert.equal(await restarted.get(id, secret), "가상 양식");
  await assert.rejects(restarted.get(id, secret + "wrong"));
  restarted.lock();
  await assert.rejects(restarted.get(id, secret));
  assert.deepEqual(await restarted.list(), []);
});
test("logout while encrypting blocks late writes", async () => {
  const store = device();
  let active = true;
  const session = vault(
    store,
    async () => a,
    () => active,
  );
  await session.unlock();
  const pending = session.put("가상", secret);
  active = false;
  await assert.rejects(pending);
  assert.equal(store.data.size, 0);
});
test("saved message is shown only after an actual save, not on list refresh", () => {
  assert.equal(savedListMessage(true, true), "양식을 저장했습니다.");
  assert.equal(
    savedListMessage(true, false),
    "양식을 저장했습니다. 목록을 불러오지 못했습니다. 목록을 새로고침해 주세요.",
  );
  assert.equal(savedListMessage(false, true), "저장한 양식 목록을 불러왔습니다.");
  assert.equal(savedListMessage(false, false), "목록을 불러오지 못했습니다. 목록을 새로고침해 주세요.");
});
