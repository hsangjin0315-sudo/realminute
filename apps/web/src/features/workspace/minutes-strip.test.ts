import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { stripHeaderDuplicates } from "./minutes-strip.ts";

const DOC =
  '<h1 id="a">데모 회의</h1>\n<p>2026-09-30. 데모 조직</p>\n<h2 id="o">회의 개요</h2>\n<ul>\n' +
  "<li>목적: 쟁점 확인</li>\n<li>일시: 2026-09-30 14:00~</li>\n<li>장소: 3층</li>\n<li>참석자: 가나, 다라</li>\n</ul>\n" +
  '<h2 id="d">결정사항</h2>\n<ul>\n<li>장소: 이 항목은 다른 구간이라 남는다</li>\n</ul>';

describe("stripHeaderDuplicates", () => {
  it("removes the h1, the dated line under it and the header-label bullets of the first section", () => {
    const out = stripHeaderDuplicates(DOC);
    assert.ok(out.startsWith('<h2 id="o">회의 개요</h2>'));
    assert.ok(out.includes("목적: 쟁점 확인"));
    assert.ok(!out.includes("일시:") && !out.includes("참석자:"));
    assert.ok(!out.includes("<li>장소: 3층"));
    assert.ok(out.includes("이 항목은 다른 구간이라 남는다"), "later sections are untouched");
  });
  it("matches full-width colons and bold labels", () => {
    const out = stripHeaderDuplicates("<h2>개요</h2><ul><li><strong>회의 일시</strong>： 오늘</li><li>참석 인원: 3명</li><li>비고: 유지</li></ul>");
    assert.ok(!out.includes("회의 일시") && !out.includes("참석 인원"));
    assert.ok(out.includes("비고: 유지"));
  });
  it("is conservative: keeps a non-first h1, a p without a date, and similar-looking labels", () => {
    const notFirst = "<p>머리말</p><h1>제목</h1><h2>개요</h2><ul><li>목적: x</li></ul>";
    assert.equal(stripHeaderDuplicates(notFirst), notFirst);
    const noDate = stripHeaderDuplicates("<h1>제목</h1><p>요약 문장</p><h2>개요</h2><ul><li>일시적 장애: 유지</li><li>장소 선정: 유지</li></ul>");
    assert.ok(noDate.startsWith("<p>요약 문장</p>"));
    assert.ok(noDate.includes("일시적 장애: 유지") && noDate.includes("장소 선정: 유지"));
  });
  it("drops a list that became empty and leaves documents without h2 alone", () => {
    assert.equal(stripHeaderDuplicates("<h2>개요</h2><ul><li>일시: a</li></ul><h2>다음</h2>"), "<h2>개요</h2><h2>다음</h2>");
    assert.equal(stripHeaderDuplicates("<p>본문</p>"), "<p>본문</p>");
  });
  it("removes the whole header block under the h1: project line, date/issuer line and rule", () => {
    const out = stripHeaderDuplicates("<h1>데모 회의</h1>\n<p>-데모 사업</p>\n<p>2026-09-30. 데모 조직;</p>\n<hr>\n<h2>회의 개요</h2><ul><li>목적: x</li></ul>");
    assert.ok(out.startsWith("<h2>회의 개요</h2>"), out);
  });
  it("removes the participants item together with its nested per-organization list", () => {
    const html = "<h2>회의 개요</h2>\n<ul>\n<li>목적: x</li>\n<li>참석자:\n<ul>\n<li>가 기관: 가나 선임</li>\n<li>나 기관: 다라</li>\n</ul>\n</li>\n<li>비고: 유지</li>\n</ul>";
    const out = stripHeaderDuplicates(html);
    assert.ok(!out.includes("기관"), out);
    assert.ok(out.includes("목적: x") && out.includes("비고: 유지"));
    assert.equal((out.match(/<li/g) ?? []).length, (out.match(/<\/li>/g) ?? []).length);
  });
  it("keeps a nested list under a non-label item", () => {
    const out = stripHeaderDuplicates("<h2>개요</h2><ul><li>목적:<ul><li>일시: 하위라 그대로</li></ul></li></ul>");
    assert.ok(out.includes("목적:") && out.includes("하위라 그대로"));
  });
  it("keeps the real dated summary after the separate canonical project and issuer paragraphs", () => {
    const html = "<h1>Demo title</h1><p>-Demo project</p><p>2026-10-18. Demo issuer;</p>"
      + "<p>Demo summary for 2026-10-20 stays editable.</p><h2>Decisions</h2><p>Demo body</p>";
    const out = stripHeaderDuplicates(html);
    assert.ok(out.startsWith("<p>Demo summary for 2026-10-20 stays editable.</p>"));
    assert.ok(out.includes("Demo body"));
    assert.ok(!out.includes("Demo project") && !out.includes("Demo issuer") && !out.includes("Demo title"));
  });
});
