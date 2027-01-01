import assert from "node:assert/strict";
import test from "node:test";
import { closePhoneLink, openPhoneLink, phoneLinkStore, refreshPhoneLink, revokePhone, turnPhoneLinkOff } from "./phone-link.ts";

function delayedResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}

function desktop(canDisable: boolean) {
  const pc = {
    running: true,
    devices: [{ device_id: "mine", paired_at: 1800000000 }],
    writes: [] as Record<string, string>[],
    failure: "",
  };
  globalThis.fetch = async (_, init) => {
    if (init?.method !== "POST") {
      return Response.json({
        ok: true, listener_running: pc.running, can_disable: canDisable,
        devices: pc.devices, pending: false, issue: "",
      });
    }
    const body = JSON.parse(String(init.body));
    pc.writes.push(body);
    if (pc.failure) return Response.json({ error: pc.failure }, { status: 403 });
    if (body.action === "disable") pc.running = false;
    if (body.action === "revoke") pc.devices = pc.devices.filter((d) => d.device_id !== body.device_id);
    return Response.json({ ok: true });
  };
  return pc;
}

test("account controls release the last phone without stopping the shared listener", async () => {
  const pc = desktop(false);
  await openPhoneLink();
  await turnPhoneLinkOff();
  assert.deepEqual(pc.writes, []);
  assert.equal(phoneLinkStore.get().canDisable, false);
  await revokePhone("mine");
  assert.deepEqual(pc.writes, [{ action: "revoke", device_id: "mine" }]);
  assert.deepEqual(phoneLinkStore.get().devices, []);
  assert.equal(phoneLinkStore.get().enabled, true);
  assert.equal(phoneLinkStore.get().canDisable, false);
});

test("failed actions report the refusal and leave the same action available for retry", async () => {
  for (const stop of [false, true]) {
    const pc = desktop(stop);
    const act = stop ? turnPhoneLinkOff : () => revokePhone("mine");
    await openPhoneLink();
    pc.failure = "권한을 확인하세요.";
    await act();
    const failed = phoneLinkStore.get();
    assert.equal(failed.error, pc.failure);
    assert.equal(failed.notice, "");
    assert.equal(failed.busy, false);
    assert.equal(failed.enabled, true);
    assert.deepEqual(failed.devices, pc.devices);
    pc.failure = "";
    await act();
    assert.equal(phoneLinkStore.get().error, "");
    assert.equal(phoneLinkStore.get().enabled, !stop);
    assert.equal(phoneLinkStore.get().devices.length, stop ? 1 : 0);
  }
});

test("a late status reply cannot undo a confirmed stop", async () => {
  desktop(true);
  await openPhoneLink();
  const send = globalThis.fetch;
  const wait = delayedResponse();
  globalThis.fetch = () => wait.promise;
  const stale = refreshPhoneLink();
  globalThis.fetch = send;
  await turnPhoneLinkOff();
  wait.resolve(Response.json({ devices: [], listener_running: true, can_disable: true }));
  await stale;
  assert.equal(phoneLinkStore.get().enabled, false);
});

test("a previous window cannot report a release in the next account", async () => {
  desktop(false);
  await openPhoneLink();
  const wait = delayedResponse();
  globalThis.fetch = () => wait.promise;
  const pending = revokePhone("mine");
  closePhoneLink();
  desktop(false);
  await openPhoneLink();
  wait.resolve(Response.json({ ok: true }));
  await pending;
  assert.equal(phoneLinkStore.get().notice, "");
  assert.equal(phoneLinkStore.get().devices.length, 1);
});
