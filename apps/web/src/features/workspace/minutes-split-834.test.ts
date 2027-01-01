import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { joinMinutesHeader, minutesOffset, splitMinutesHeader } from "./minutes-split.ts";

function standardMinutes(title: string, project: string, date: string, venue: string, body: string): string {
  return "# " + title + "\n-" + project + "\n\n" + date + ". Demo issuer;\n\n"
    + "Demo real summary mentioning 2026-10-20.\n\n## 회의 개요\n- 목적: Demo purpose\n"
    + "- 일시: " + date + " 14:00~15:00\n- 장소: " + venue + "\n\n## Decisions\n- " + body + "\n";
}

function canonical(original: string, text: string): string {
  return joinMinutesHeader(splitMinutesHeader(original).parts, splitMinutesHeader(text).body);
}

function assertRoundTrip(saved: string, editedBody: string): void {
  assert.equal(splitMinutesHeader(saved).body, editedBody);
  assert.equal(joinMinutesHeader(splitMinutesHeader(saved).parts, splitMinutesHeader(saved).body), saved);
  for (let i = 0; i <= editedBody.length; i++) {
    const source = minutesOffset(saved, i, true);
    assert.equal(minutesOffset(saved, source, false), i);
    if (i < editedBody.length) assert.equal(saved[source], editedBody[i]);
  }
}

describe("minutes consecutive hidden header reinsertion", () => {
  it("recovers the old body under the winning prefix with the blank line in place", () => {
    const old = standardMinutes("Demo old title", "Demo old project", "2026-10-17", "Demo old venue", "Demo retained body");
    const current = standardMinutes("Demo current title", "Demo current project", "2026-10-18", "Demo current venue", "Demo saved body");
    const posted = canonical(current, splitMinutesHeader(old).body);
    assert.equal(posted, standardMinutes("Demo current title", "Demo current project",
      "2026-10-18", "Demo current venue", "Demo retained body"));
    assertRoundTrip(posted, splitMinutesHeader(old).body);
  });

  it("keeps chained hidden lines ordered directly after the visible item", () => {
    const doc = standardMinutes("Demo title", "Demo project", "2026-10-18", "Demo venue", "Demo body");
    const { body, parts } = splitMinutesHeader(doc);
    const lines = body.split("\n");
    const purpose = lines.findIndex((l) => l.startsWith("- 목적:"));
    assert.ok(purpose >= 0);
    lines.splice(purpose + 1, 0, "중간메모");
    const edited = lines.join("\n");
    const saved = joinMinutesHeader(parts, edited);
    const order = ["- 목적: Demo purpose", "중간메모", "- 일시:", "- 장소: Demo venue", "", "## Decisions"];
    let prev = -1;
    for (const marker of order) {
      const idx = marker === "" ? saved.indexOf("- 장소: Demo venue\n\n") + "- 장소: Demo venue\n".length : saved.indexOf(marker);
      assert.ok(idx > prev, `${marker || "(blank)"} should stay after the previous lines`);
      prev = idx;
    }
    assertRoundTrip(saved, edited);
  });

  it("keeps the blank before the next section when nothing is edited", () => {
    const doc = standardMinutes("Demo title", "Demo project", "2026-10-18", "Demo venue", "Demo body");
    const { body, parts } = splitMinutesHeader(doc);
    assert.equal(joinMinutesHeader(parts, body), doc);
  });
});

describe("minutes separated hidden header groups", () => {
  const roundTrip = (doc: string) => {
    const { body, parts } = splitMinutesHeader(doc);
    assert.equal(joinMinutesHeader(parts, body), doc);
  };

  it("restores groups separated by a repeated blank anchor", () => {
    roundTrip("## Overview\n- 일시: Demo date\n\n- 장소: Demo room\n\n## Decisions\n- Demo decision\n");
  });

  it("restores groups separated by a repeated nonblank anchor", () => {
    roundTrip("## Overview\n- 일시: Demo date\nDemo note\n- 장소: Demo room\nDemo note\n- 참석자: Demo guest\nDemo note\n\n## Decisions\n- Demo decision\n");
  });

  it("keeps a typed line before a repeated anchor in place", () => {
    const doc = "## Overview\n- 일시: Demo date\nDemo note\n- 장소: Demo room\nDemo note\n\n## Decisions\n- Demo decision\n";
    const { body, parts } = splitMinutesHeader(doc);
    const edited = body.replace("## Overview\n", "## Overview\nDemo typed\n");
    assert.equal(joinMinutesHeader(parts, edited),
      "## Overview\nDemo typed\n- 일시: Demo date\nDemo note\n- 장소: Demo room\nDemo note\n\n## Decisions\n- Demo decision\n");
  });
});

describe("minutes hidden header groups after edits", () => {
  const edit = (doc: string, change: (body: string) => string) => {
    const { body, parts } = splitMinutesHeader(doc);
    const edited = change(body);
    const saved = joinMinutesHeader(parts, edited);
    assert.equal(splitMinutesHeader(saved).body, edited);
    return saved;
  };

  it("keeps a group before its line when an earlier blank line is deleted", () => {
    const doc = "## O\n- 목적 note\n\n메모\n- 일시: x\n\n결론\n\n## D\n";
    assert.equal(edit(doc, (b) => b.replace("- 목적 note\n\n", "- 목적 note\n")),
      "## O\n- 목적 note\n메모\n- 일시: x\n\n결론\n\n## D\n");
  });

  it("keeps groups in place when blank lines are added under the heading", () => {
    const doc = "## O\n\n- 일시: x\nA\n- 장소: y\n\n## D\n";
    assert.equal(edit(doc, (b) => b.replace("## O\n", "## O\n\n\n")),
      "## O\n\n\n\n- 일시: x\nA\n- 장소: y\n\n## D\n");
  });

  it("moves a group to the next surviving line when its line is deleted, leaving later groups alone", () => {
    const doc = "## O\n- 일시: x\nA\n- 장소: y\nB\nC\n\n## D\n";
    assert.equal(edit(doc, (b) => b.replace("A\n", "")),
      "## O\n- 일시: x\n- 장소: y\nB\nC\n\n## D\n");
    assert.equal(edit(doc, (b) => b.replace("B\n", "")),
      "## O\n- 일시: x\nA\n- 장소: y\nC\n\n## D\n");
  });

  it("keeps each group with its own repeated line after an edit", () => {
    const doc = "## O\n- 일시: x\nN\n- 장소: y\nN\n\n## D\n";
    assert.equal(edit(doc, (b) => b.replace("## O\n", "## O\nT\n").replace("N\n\n", "N\nU\n\n")),
      "## O\nT\n- 일시: x\nN\n- 장소: y\nN\nU\n\n## D\n");
  });

  it("round-trips CRLF bodies unchanged", () => {
    const doc = "## O\r\n- 일시: x\r\nA\r\n- 장소: y\r\n\r\n## D\r\n";
    const { body, parts } = splitMinutesHeader(doc);
    assert.equal(joinMinutesHeader(parts, body), doc);
  });
});
