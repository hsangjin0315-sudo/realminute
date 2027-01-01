// #488: a failed review-changes load must show its cause and offer a retry,
// instead of hiding the chip exactly like "review changed nothing".
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { errMsg, getJSON } from "../../lib/api.ts";
import { parseReviewChanges } from "./review-changes.ts";

describe("review-changes load failure (#488)", () => {
  it("a rejected request keeps its cause and a retry recovers the list", async () => {
    const realFetch = globalThis.fetch;
    let calls = 0;
    (globalThis as any).fetch = async () => {
      calls += 1;
      if (calls === 1) {
        return new Response(JSON.stringify({ ok: false, error: "DB 읽기 실패" }), { status: 500 });
      }
      return Response.json({
        ok: true, source: "reviewer", of_version: 2,
        changes: [{ type: "사실 정정", section: "", before: "a", after: "b", reason: "" }],
      });
    };
    try {
      // Mirror the component's chain: error state keeps the cause, retry reloads.
      let data: ReturnType<typeof parseReviewChanges> | null = null;
      let error: string | null = null;
      const load = () => getJSON("/api/meetings/minutes/review-changes?session_id=m&version=3")
        .then((d) => { data = parseReviewChanges(d); error = null; })
        .catch((err) => { error = errMsg(err); });
      await load();
      assert.equal(data, null);
      assert.equal(error, "DB 읽기 실패");
      await load(); // retry
      assert.equal(error, null);
      const recovered = (data as ReturnType<typeof parseReviewChanges> | null)?.changes;
      assert.equal(recovered?.length, 1);
    } finally {
      (globalThis as any).fetch = realFetch;
    }
  });
});
