import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { TRASH_TITLE_CLASS, trashTitleText } from "./trash-title.ts";
import { formatSessionWhen } from "../../lib/policy.ts";
import type { Session } from "../../types.ts";

describe("long text (#889)", () => {
  it("trash title class wraps long text and the fallback fills an empty title", () => {
    assert.match(TRASH_TITLE_CLASS, /break-words/);
    assert.doesNotMatch(TRASH_TITLE_CLASS, /whitespace-nowrap|truncate/);
    const long = "가".repeat(200);
    assert.equal(trashTitleText(` ${long} `), long);
    assert.equal(trashTitleText("  "), "제목 없는 회의");
  });

  it("an unparseable date never shows the word invalid", () => {
    const s = { session_id: "s", status: "completed", status_bucket: "active", created_at: "invalid-date", meeting_date: "" } as Session;
    assert.doesNotMatch(formatSessionWhen(s), /invalid/i);
  });
});
