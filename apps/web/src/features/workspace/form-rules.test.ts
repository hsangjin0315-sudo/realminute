import { test } from "node:test";
import assert from "node:assert/strict";
import { propose, snapshot, resolve } from "./form-rules.ts";

test("no model without consent; reject invalid locations and duplicate labels", async () => {
  let calls = 0;
  const model = async (labels: string[]) => {
    calls++;
    assert.deepEqual(labels, ["date", "회의명", "회의명", "결재"]);
    return '[{"index":0,"key":"date"},{"index":1,"key":"title"},{"index":3,"key":"fake"},{"index":7,"key":"body"}]';
  };
  const labels = ["date", "회의명", "회의명", "결재"];
  assert.deepEqual(await propose(labels, false, model), {});
  assert.equal(calls, 0);
  assert.deepEqual(await propose(labels, true, model), { 0: "date" });
  assert.equal(calls, 1);
});
test("pin version and variant, retain manual values outside rules", () => {
  assert.throws(() => snapshot("a", null, "main"));
  assert.equal(
    snapshot("a", 2, "external"),
    "/api/meetings/minutes/download?session_id=a&version=2&variant=external",
  );
  assert.deepEqual(resolve(["date", "title", "body", "custom"], "# 회의명\n2026-12-21\n내용", { 3: "승인" }), [
    "2026-12-21",
    "회의명",
    "# 회의명\n2026-12-21\n내용",
    "승인",
  ]);
});

test("ambiguous and custom mappings require explicit confirmation", async () => {
  const { pending, missingFonts } = await import("./form-rules.ts");
  assert.deepEqual(pending(["date", "제목", "제목", "항목"], ["date", "title", "empty", "custom"], []), [1, 2, 3]);
  assert.deepEqual(pending(["date", "제목", "제목", "항목"], ["date", "title", "empty", "custom"], [1, 2, 3]), []);
  assert.deepEqual(missingFonts(["고정", "없음"], ["고정"]), ["없음"]);
});

test("only an explicit export choice consumes one final Markdown line terminator", () => {
  for (const body of ["첫 줄", "첫 줄  ", "첫 줄\n", "첫 줄\n\n", "첫 줄\n\n둘째 📝  \n\n\n"]) {
    const rules = ["body", "custom"] as const;
    const manual = { 1: "그대로\n" };
    assert.deepEqual(resolve([...rules], body, manual), [body, manual[1]]);
    assert.deepEqual(resolve([...rules], body, manual, true), [
      body.endsWith("\n") ? body.slice(0, -1) : body,
      manual[1],
    ]);
    assert.deepEqual(resolve(["body"], body, { 0: "직접\n" }, true), ["직접\n"]);
  }
});
