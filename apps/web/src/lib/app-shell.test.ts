import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { config } from "./config.ts";
import { session } from "./csrf.ts";
import { resetNativeBridgeForTest } from "./native-bridge.ts";
import { prepareOfflineShell } from "./offline-shell.ts";

const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });

const SCRIPT = `const end = "</script>"; const open = "<!--<script>";`;
let script = SCRIPT;
let assetStatus = 200;
let sent: { version: string; html: string }[] = [];
let accepts = true;
let features: string[] = ["offlineStart"];
const origin = "https://meetings.example";

function installApp() {
  const listeners = new Set<(event: Event) => void>();
  const reply = (id: string, payload: unknown) => queueMicrotask(() => {
    for (const listener of listeners) listener({ detail: { id, payload } } as unknown as Event);
  });
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    location: { origin },
    addEventListener: (_: string, listener: (event: Event) => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: (event: Event) => void) => listeners.delete(listener),
    webkit: { messageHandlers: { realminuteNative: { postMessage(body: Record<string, any>) {
      if (body.action === "getCapabilities") reply(body.id, { ok: true, features, serverOrigin: origin });
      else {
        sent.push({ version: body.version, html: body.html });
        reply(body.id, { ok: accepts });
      }
    } } } },
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    querySelector: (selector: string) => selector.startsWith("script")
      ? { src: `${origin}/static/app/meetings-app.js` } : { href: `${origin}/static/app/meetings-app.css` },
  } });
  resetNativeBridgeForTest();
}

beforeEach(() => {
  store.clear(); sent = []; accepts = true; features = ["offlineStart"]; script = SCRIPT; assetStatus = 200;
  config.features = [...config.features, "accounts"]; config.userEmail = "a@example.com"; session().userId = "local:a";
  globalThis.fetch = async (input) => {
    const url = String(input);
    if (url.includes("device-profile")) return Response.json({ principal: "a".repeat(64) });
    return new Response(url.endsWith(".js") ? script : "body{}</style>", { status: assetStatus });
  };
  installApp();
});

const inline = (html: string) => html.match(/<script type="module">([\s\S]*?)<\/script>/)![1];

test("the app is handed one self-contained screen that names no account", async () => {
  await prepareOfflineShell();
  assert.equal(sent.length, 1);
  const { html } = sent[0];
  assert.match(html, /<div id="app" data-device-offline="1" data-logout="none" data-features="[^"]*accounts/);
  for (const trace of ["data-user-id", "local:a", "a@example.com", "a".repeat(64), " src=", "<link"]) {
    assert.ok(!html.includes(trace), trace);
  }
  assert.equal(html.match(/<\/script>/g)!.length, 1);
  assert.equal(html.match(/<\/style>/g)!.length, 1);
  assert.ok(!inline(html).includes("<!--"));
  assert.equal(new Function(`${inline(html)}; return [end, open];`)().join(""), "</script><!--<script>");
  const hash = createHash("sha256").update(inline(html)).digest("base64");
  assert.ok(html.includes(`script-src 'sha256-${hash}'`), "the policy allows exactly this script");
});

test("the same screen is sent once, a changed one again, and a refused one next time", async () => {
  accepts = false;
  await prepareOfflineShell();
  accepts = true;
  await prepareOfflineShell();
  await prepareOfflineShell();
  assert.equal(sent.length, 2);
  script = "const changed = 1;";
  await prepareOfflineShell();
  assert.equal(sent.length, 3);
  assert.notEqual(sent[2].version, sent[1].version);
});

test("an older app and a failed download are sent nothing", async () => {
  features = [];
  installApp();
  await prepareOfflineShell();
  features = ["offlineStart"]; assetStatus = 502;
  installApp();
  await prepareOfflineShell();
  assert.deepEqual(sent, []);
});
