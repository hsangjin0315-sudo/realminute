import assert from "node:assert/strict";
import test from "node:test";
import { closePhoneLink, openPhoneLink, phoneLinkStore, refreshPhoneLink, revokePhone, showPhoneQr, turnPhoneLinkOff } from "./phone-link.ts";

function fakePc() {
  const pc = {
    enabled: false,
    running: undefined as boolean | undefined,
    devices: [] as { device_id: string; paired_at: number }[],
    issue: "",
    posted: [] as Record<string, string>[],
    fail: "",
    pairFromPhone() {
      pc.issue = "";
      pc.devices.push({ device_id: "phone-a", paired_at: 1800000000 });
    },
  };
  globalThis.fetch = (async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") {
      return Response.json({
        ok: true,
        listener_enabled: pc.enabled,
        ...(pc.running === undefined ? {} : { listener_running: pc.running }),
        devices: pc.devices,
        pending: !!pc.issue,
        issue: pc.issue,
      });
    }
    const body = JSON.parse(String(init.body));
    pc.posted.push(body);
    if (pc.fail) return Response.json({ error: pc.fail }, { status: 409 });
    if (body.action === "qr") {
      pc.enabled = true;
      pc.issue = `issue-${pc.posted.length}`;
      return Response.json({ ok: true, qr: "RM2|example", issue: pc.issue, expires: 1800000300 });
    }
    if (body.action === "disable") pc.enabled = false;
    if (body.action === "revoke") pc.devices = pc.devices.filter((d) => d.device_id !== body.device_id);
    if (body.action === "cancel") pc.issue = "";
    return Response.json({ ok: true });
  }) as typeof fetch;
  return pc;
}

test("opening the screen leaves the connection off and sends nothing", async () => {
  const pc = fakePc();
  await openPhoneLink();
  assert.equal(phoneLinkStore.get().enabled, false);
  assert.equal(phoneLinkStore.get().loaded, true);
  assert.deepEqual(pc.posted, []);
});

test("a QR code stays until a phone uses it, then the phone is listed", async () => {
  const pc = fakePc();
  await openPhoneLink();
  await showPhoneQr();
  assert.equal(phoneLinkStore.get().enabled, true);
  assert.equal(phoneLinkStore.get().qr?.text, "RM2|example");
  await refreshPhoneLink();
  assert.ok(phoneLinkStore.get().qr);
  pc.pairFromPhone();
  await refreshPhoneLink();
  assert.equal(phoneLinkStore.get().qr, null);
  assert.equal(phoneLinkStore.get().notice, "휴대폰을 연결했습니다.");
  assert.deepEqual(phoneLinkStore.get().devices.map((d) => d.device_id), ["phone-a"]);
});

test("closing the screen cancels the unused code", async () => {
  const pc = fakePc();
  await openPhoneLink();
  await showPhoneQr();
  closePhoneLink();
  await new Promise((done) => setImmediate(done));
  assert.deepEqual(pc.posted.at(-1), { action: "cancel", issue: "issue-1" });
});

test("a code that arrives after the screen closed is cancelled", async () => {
  const pc = fakePc();
  await openPhoneLink();
  const asked = showPhoneQr();
  closePhoneLink();
  await asked;
  await new Promise((done) => setImmediate(done));
  assert.equal(phoneLinkStore.get().qr, null);
  assert.equal(pc.posted.at(-1)?.action, "cancel");
});

test("a phone is released one at a time and the connection can be turned off", async () => {
  const pc = fakePc();
  pc.enabled = true;
  pc.pairFromPhone();
  await openPhoneLink();
  await revokePhone("phone-a");
  assert.deepEqual(pc.posted.at(-1), { action: "revoke", device_id: "phone-a" });
  assert.deepEqual(phoneLinkStore.get().devices, []);
  await turnPhoneLinkOff();
  assert.equal(phoneLinkStore.get().enabled, false);
  assert.equal(phoneLinkStore.get().busy, false);
});

test("a refused start shows the server's reason and stays off", async () => {
  const pc = fakePc();
  pc.fail = "휴대폰과 같은 네트워크 하나만 연결하고 VPN을 끈 뒤 다시 시도하세요.";
  await openPhoneLink();
  await showPhoneQr();
  assert.equal(phoneLinkStore.get().error, pc.fail);
  assert.equal(phoneLinkStore.get().enabled, false);
  assert.equal(phoneLinkStore.get().busy, false);
});

test("a saved listener that failed to start on restart shows as off", async () => {
  const pc = fakePc();
  pc.enabled = true;
  pc.running = false;
  await openPhoneLink();
  assert.equal(phoneLinkStore.get().enabled, false);
  assert.equal(phoneLinkStore.get().loaded, true);
});
