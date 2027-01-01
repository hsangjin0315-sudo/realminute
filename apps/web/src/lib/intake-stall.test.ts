// 화면이 꺼진 사이 멈춘 클라우드 접수 요청: 화면이 돌아오면 끊고 다시 보낸다. node --test로 실행한다.
import { it } from "node:test";
import assert from "node:assert/strict";

const doc = Object.assign(new EventTarget(), { hidden: false, getElementById: () => null });
(globalThis as any).document = doc;
const { PART_BYTES, sendViaIntake } = await import("./intake.ts");
const { retryable } = await import("./api.ts");

it("화면이 꺼지기 전에 시작해 멈춘 요청은 화면이 돌아오면 끊고 다시 보낸다", async () => {
  let first = true;
  const seen: string[] = [];
  globalThis.fetch = ((url: string, init: RequestInit = {}) => {
    seen.push(`${init.method ?? "GET"} ${String(url).split("/").pop()}`);
    if (first) {
      first = false;
      // 답도 오류도 없이 멈춘 요청(끊어야만 끝난다).
      return new Promise((_, reject) => init.signal?.addEventListener("abort", () =>
        reject(Object.assign(new Error("aborted"), { name: "AbortError" }))));
    }
    const body = init.method === "GET" ? { ok: true, parts: [], bytes: 0, sealed: false } : { ok: true };
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  }) as typeof fetch;
  const send = async <T>(fn: () => Promise<T>): Promise<T> => {
    for (let i = 0; ; i++) {
      try { return await fn(); } catch (err) { if (!retryable(err) || i > 3) throw err; }
    }
  };
  const done = sendViaIntake({ url: "https://intake.example", key: "k", expiresAt: 4102444800 }, "item-stall",
    new Blob([new Uint8Array(PART_BYTES + 1)]), { kind: "upload", upload_query: "", mime_type: "audio/webm", steps: [] }, send);
  await new Promise((r) => setTimeout(r, 10));
  doc.hidden = true; doc.dispatchEvent(new Event("visibilitychange"));
  doc.hidden = false; doc.dispatchEvent(new Event("visibilitychange"));
  await done;
  assert.equal(seen[0], seen[1], "멈춘 요청을 같은 내용으로 다시 보낸다");
  assert.ok(seen.some((c) => c.endsWith("seal")), "끝까지 보내 봉인한다");
});
