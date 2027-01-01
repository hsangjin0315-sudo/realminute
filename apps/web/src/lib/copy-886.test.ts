import { afterEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { getJSON, postJSON } from "./api.ts";
import { versionLabel } from "./format.ts";
import { audioStepLabels } from "../ui/progress-donut-core.ts";

describe("wording bundle 886: plain fallbacks and consistent file words", () => {
  afterEach(() => {
    mock.restoreAll();
  });

  it("falls back to a plain sentence instead of a status code", async () => {
    for (const call of [
      () => postJSON("/example/request", {}),
      () => getJSON("/example/query"),
    ]) {
      mock.method(globalThis, "fetch", async () => Response.json({}, { status: 500 }));
      await assert.rejects(call, (err: unknown) => {
        assert.equal((err as Error).message, "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.");
        return true;
      });
      mock.restoreAll();
    }
  });

  it("keeps the server reason when the server sends one", async () => {
    mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "synthetic cause" }, { status: 500 }));
    await assert.rejects(postJSON("/example/request", {}), /synthetic cause/);
  });

  it("calls the upload step 보내기 like the rest of the flow", () => {
    assert.equal(audioStepLabels("upload")[0], "파일 보내기");
    assert.equal(audioStepLabels("recording")[0], "녹음 저장");
  });

  it("names the external variant 제출용 like the export menu", () => {
    const label = versionLabel({ version: 2, files: [{ name: "x.md", kind: "external" }] }, 2);
    assert.match(label, /제출용 포함/);
    assert.doesNotMatch(label, /외부제출형/);
  });
});
