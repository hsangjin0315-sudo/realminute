import assert from "node:assert/strict";
import test from "node:test";
import {
  folderStatus, importModelFile, pickModelFile, resetSourceFolderForTest, sourceStore,
} from "./source-folder.ts";

test("downloading and model failure keep word search visible with their own guidance", () => {
  const downloading = folderStatus({ supported: true, state: "downloading", done: 3, total: 4 });
  const failed = folderStatus({ supported: true, state: "failed" });
  const missing = folderStatus({ supported: true, state: "missing_model" });
  assert.match(downloading, /75%/);
  assert.match(downloading, /단어로 찾습니다/);
  assert.notEqual(downloading, failed);
  assert.notEqual(failed, missing);
  assert.match(failed, /단어로 찾습니다/);
});

test("bringing in a model file posts its path", async () => {
  const sent: unknown[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url === "/api/source-folder" && init?.method) sent.push(JSON.parse(String(init.body)));
    return Response.json({ ok: true, supported: true, folder: "/demo", semantic: true, state: "ready" });
  }) as typeof fetch;
  globalThis.window = { realminuteDesktop: { chooseModelFile: async () => ({ ok: true, file: "/demo/model.gguf" }) } } as never;
  resetSourceFolderForTest();

  await importModelFile("/demo/model.gguf");
  await pickModelFile();
  assert.deepEqual(sent, [{ model: "/demo/model.gguf" }, { model: "/demo/model.gguf" }]);
  assert.equal(sourceStore.get().source?.state, "ready");
  delete (globalThis as { window?: unknown }).window;
});
