import assert from "node:assert/strict";
import { createRequire, registerHooks } from "node:module";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { buildSync } from "esbuild";
import { getNativeBridge, resetNativeBridgeForTest } from "../../lib/native-bridge.ts";

test("meeting list listens for recording changes without polling its own replies", async (t) => {
  const loader = registerHooks({
    load(url, context, next) {
      if (!url.endsWith(".tsx")) return next(url, context);
      const build = buildSync({ entryPoints: [fileURLToPath(url)], write: false, format: "esm", jsx: "automatic" });
      return { format: "module", source: build.outputFiles[0].contents, shortCircuit: true };
    },
  });
  t.after(() => loader.deregister());
  const React: typeof import("react") = createRequire(import.meta.url)("react");
  let effect: import("react").EffectCallback;
  t.mock.method(React, "useEffect", (fn: import("react").EffectCallback) => { effect = fn; });
  const { LocalRecordingsPanel } = await import("./LocalRecordings.ts");
  const { renderToStaticMarkup } = await import("react-dom/server");
  const posted: { action: string; id: string }[] = [];
  const origin = "https://realminute.example";
  const host = { postMessage: (msg: typeof posted[number]) => posted.push(msg) };
  const page = Object.assign(new EventTarget(), { location: { origin }, webkit: { messageHandlers: { realminuteNative: host } } });
  Object.assign(globalThis, { window: page });
  t.after(() => {
    resetNativeBridgeForTest();
    Reflect.deleteProperty(globalThis, "window");
  });
  const send = (detail: object) => page.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
  const bridge = getNativeBridge()!;
  const caps = bridge.getCapabilities();
  send({ id: posted.pop()!.id, payload: { ok: true, serverOrigin: origin, features: ["recordingUploadQueue"] } });
  await caps;
  const render = () => renderToStaticMarkup(React.createElement(LocalRecordingsPanel));
  const row = { key: "a".repeat(32), status: "retrying" };
  const reply = async (id: string) => {
    send({ id, payload: { ok: true, rows: [row] } });
    await setImmediate();
  };
  for (const end of ["minutes-logout", "login", "minutes-session-ended", "minutes-native-session-ended",
    "minutes-native-account-unverified"]) {
    await t.test(end, async (sub) => {
      posted.length = 0;
      render();
      const cleanup = effect();
      if (cleanup) sub.after(cleanup);
      assert.equal(posted[0].action, "listRecordings");
      for (let i = 0; i < 5 && posted[i]; i++) await reply(posted[i].id);
      assert.match(render(), /다시 보내기/);
      const initial = posted.length;
      send({ event: "segmentUploadState", payload: { state: "completed" } });
      const pending = posted.at(-1)!;
      assert.equal(posted.length, initial + 1);
      if (end === "login") send({ event: "segmentUploadState", payload: { state: "login" } });
      else page.dispatchEvent(new Event(end));
      assert.equal(render().includes("다시 보내기"), false);
      await reply(pending.id);
      assert.equal(render().includes("다시 보내기"), false);
      assert.equal(initial, 1, "a list response must not request another list");
      send({ event: "segmentUploadState", payload: { state: "retrying" } });
      assert.equal(posted.length, initial + 1, "wait for account verification");
    });
  }
});
