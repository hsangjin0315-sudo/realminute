import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { joinMinutesHeader, splitMinutesHeader } from "./minutes-split.ts";
import { minutesOffset } from "./minutes-split.ts";

const MD =
  "# 데모 회의\n\n2026-09-30. 데모 조직\n\n## 회의 개요\n- 목적: 쟁점 확인\n- 일시: 2026-09-30 14:00~\n- 장소: 3층\n" +
  "- 참석자: 가나\n  - 다라\n  - 마바\n## 결정사항\n- 장소: 다른 절이라 남는다\n";

describe("minutes markdown split and join", () => {
  it("preserves rewritten bodies through repeated canonicalization and heading transitions", () => {
    const saved = splitMinutesHeader(MD).parts;
    let current = MD;
    for (const body of ["", "x", "xy", "##", "## ", "## 개요\n## 결정\nDemo body", "Demo plain again", "## 개요\n- 목적: Demo purpose\n\n## 결정\nDemo final body"]) {
      current = joinMinutesHeader(splitMinutesHeader(current).parts, body);
      for (let pass = 0; pass < 4; pass++) {
        current = joinMinutesHeader(saved, splitMinutesHeader(current).body);
        assert.equal(splitMinutesHeader(current).body, body);
        for (const label of ["- 일시:", "- 장소: 3층", "- 참석자:"]) {
          assert.equal(current.split(label).length - 1, /^##\s/m.test(body) ? 1 : 0);
        }
        for (let i = 0; i <= body.length; i++) {
          const source = minutesOffset(current, i, true);
          assert.equal(minutesOffset(current, source, false), i);
          if (i < body.length) assert.equal(current[source], body[i]);
        }
      }
    }
  });
  it("maps every visible cursor position through the hidden prefix and nested header bullets", () => {
    const body = splitMinutesHeader(MD).body;
    for (let i = 0; i <= body.length; i++) {
      const source = minutesOffset(MD, i, true);
      assert.equal(minutesOffset(MD, source, false), i);
      if (i < body.length) assert.equal(MD[source], body[i]);
    }
    assert.equal(minutesOffset(MD, MD.indexOf("3층"), false), body.indexOf("## 결정사항"));
  });
  it("hides the title, dated line and header bullets (with sub-items) but keeps 목적 and other sections", () => {
    const { body } = splitMinutesHeader(MD);
    assert.ok(body.startsWith("## 회의 개요\n- 목적: 쟁점 확인\n## 결정사항"));
    assert.ok(!body.includes("다라") && !body.includes("일시:") && !body.includes("# 데모 회의"));
    assert.ok(body.includes("장소: 다른 절이라 남는다"));
  });
  it("round-trips an unedited document exactly", () => {
    for (const doc of [MD, "# 제목만\n\n## 개요\n- 목적: x\n", "본문만\n있다", "# 제목\n\n요약 문단\n\n## 개요\n- 일시: a\n", "", "## 개요\n- 참석: 둘\n- 목적: y", "# 제목\n2026-01-02. 조직\n## 개요\n- **일시**: z\n- 목적: w"]) {
      const { body, parts } = splitMinutesHeader(doc);
      assert.equal(joinMinutesHeader(parts, body), doc);
    }
  });
  it("re-joins the header around an edited body and tolerates a body without the section", () => {
    const { body, parts } = splitMinutesHeader(MD);
    const out = joinMinutesHeader(parts, body.replace("쟁점 확인", "쟁점 정리"));
    assert.ok(out.startsWith("# 데모 회의\n\n2026-09-30. 데모 조직\n\n## 회의 개요"));
    assert.ok(out.includes("- 목적: 쟁점 정리") && out.includes("- 참석자: 가나\n  - 다라"));
    const noSection = joinMinutesHeader(parts, "그냥 글");
    assert.ok(noSection.includes("그냥 글") && noSection.startsWith("# 데모 회의"));
  });
  it("keeps a non-dated paragraph under the title in the body", () => {
    const { body } = splitMinutesHeader("# 제목\n\n요약 문단\n\n## 개요\n- 목적: x\n");
    assert.ok(body.startsWith("요약 문단"));
  });
});

describe("canonical project and issuer prefix (#322)", () => {
  it("hides separate header paragraphs and preserves the real summary and every visible cursor", () => {
    for (const project of ["-Demo project", "- Demo project"]) {
      const md = `# Demo title\n${project}\n\n2026-10-18. Demo issuer;\n\nDemo summary for 2026-10-19 stays editable.\n\n## 회의 개요\n- 장소: Demo room\n- 목적: Demo purpose\n\n## Decisions\n- Demo decision\n`;
      const { body, parts } = splitMinutesHeader(md);
      assert.ok(!body.includes("Demo project") && !body.includes("Demo issuer") && !body.includes("Demo title"));
      assert.ok(body.startsWith("Demo summary for 2026-10-19 stays editable."));
      assert.equal(joinMinutesHeader(parts, body), md);
      for (let i = 0; i <= body.length; i++) {
        const source = minutesOffset(md, i, true);
        assert.equal(minutesOffset(md, source, false), i);
        if (i < body.length) assert.equal(md[source], body[i]);
      }
    }
    const summary = "# Demo title\n\n- Demo summary bullet\n\n## Decisions\n- Demo decision\n";
    assert.ok(splitMinutesHeader(summary).body.startsWith("- Demo summary bullet"));
  });

  it("recovers only the old body under the complete winning prefix", () => {
    const old = "# Demo old title\n-Demo old project\n\n2026-10-17. Demo old issuer;\n\nDemo retained summary\n\n## Decisions\n- Demo retained decision\n";
    const current = "# Demo current title\n-Demo current project\n\n2026-10-18. Demo current issuer;\n\nDemo saved summary\n\n## Decisions\n- Demo saved decision\n";
    const text = joinMinutesHeader(splitMinutesHeader(current).parts, splitMinutesHeader(old).body);
    assert.ok(text.startsWith("# Demo current title\n-Demo current project\n\n2026-10-18. Demo current issuer;\n\n"));
    assert.ok(text.includes("Demo retained summary") && text.includes("Demo retained decision"));
    assert.ok(!text.includes("Demo old"));
  });
});
