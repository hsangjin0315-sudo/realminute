import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { authorChoiceOptions, type AuthorListing } from "./options.ts";

const listing: AuthorListing = {
  voice: ["gemini"],
  choices: [
    { id: "spark", name: "Spark", sends_to: ["codex", "opencode"] },
    { id: "gemini", name: "빠른 작성", sends_to: ["gemini"] },
    { id: "none", name: "이번엔 AI 없이", sends_to: [] },
  ],
};
const shown = (l: AuthorListing | null, current: string) => authorChoiceOptions(l, current).map((o) => [o.id, o.label]);

describe("writing AI dropdown", () => {
  it("shows the server's names with the outside-send mark and offers no AI for this meeting", () => {
    assert.deepEqual(shown(listing, "spark"), [["spark", "Spark · 외부 전송"], ["gemini", "빠른 작성 · 외부 전송"], ["none", "이번엔 AI 없이 · 외부 전송"]]);
  });

  it("asks to choose again when the stored choice is gone, without swapping it", () => {
    assert.deepEqual(shown(listing, "opus")[0], ["opus", "다시 선택해 주세요"]);
  });

  it("invents no choice while the list is missing", () => {
    assert.deepEqual(shown(null, "spark"), [["spark", "작성 AI 확인 중"]]);
  });
});
