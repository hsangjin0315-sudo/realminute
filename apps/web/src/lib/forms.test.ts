import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync, HwpDocument } from "@rhwp/core";
import { strFromU8, unzipSync, zipSync, strToU8 } from "fflate";
import { sample, inspect, fill } from "./hangul/index.ts";

initSync({ module: readFileSync(new URL("rhwp_bg.wasm", import.meta.resolve("@rhwp/core"))) });
for (const format of ["hwp", "hwpx"] as const) {
  test(format + " two meetings", async () => {
    const input = sample(format);
    const original = input.slice();
    const form = await inspect(input);
    assert.equal(form.format, format);
    assert.deepEqual(
      form.slots.map((s) => s.label),
      ["date", "회의명", "회의록"],
    );
    const first = await fill(form, ["2026-01-01", "첫 회의", "가 & <나>"]);
    const second = await fill(form, ["2026-01-02", "둘째 회의", "다"]);
    for (const [data, title, day] of [
      [first, "첫 회의", "2026-01-01"],
      [second, "둘째 회의", "2026-01-02"],
    ] as const) {
      const doc = new HwpDocument(data);
      try {
        assert.equal(JSON.parse(doc.getFieldList())[0].value, day);
        assert.ok(doc.getTextFileText().includes(title));
      } finally {
        doc.free();
      }
      const files = unzipSync(data);
      assert.deepEqual(files["Contents/header.xml"], unzipSync(form.bytes)["Contents/header.xml"]);
      assert.equal(strFromU8(files["Preview/PrvText.txt"]), "");
      assert.ok(!files["META-INF/rhwp-hwp5-origin"]);
    }
    assert.ok(!strFromU8(unzipSync(second)["Contents/section0.xml"]).includes("첫 회의"));
    assert.deepEqual(input, original);
    await assert.rejects(fill({ ...form, digest: "x" }, ["a", "b", "c"]));
    await assert.rejects(fill(form, ["a"]));
  });
}
test("reject hidden objects and unreviewed text", async () => {
  await assert.rejects(inspect(new Uint8Array([1, 2])));
  const files = unzipSync(sample("hwpx"));
  const key = "Contents/section0.xml";
  const xml = strFromU8(files[key]);
  for (const tag of ["<hp:memo/>", "<hp:t>기존 회의</hp:t>", "<hp:pic/>"]) {
    await assert.rejects(
      inspect(zipSync({ ...files, [key]: strToU8(xml.replace("</hp:run>", tag + "</hp:run>")) })),
    );
  }
  await assert.rejects(inspect(zipSync({ ...files, "BinData/secret.bin": new Uint8Array() })));
});

test("append overflow exactly once, preserve blank rows", async () => {
  const form = await inspect(sample());
  for (const count of [0, 1, 20]) {
    const rows = Array.from({ length: count }, (_, i) => "검토 & <결정> " + i + " 한글".repeat(30));
    const data = await fill(form, ["2026-01-01", "한글", rows.join("\n")]);
    const doc = new HwpDocument(data);
    try {
      const text = JSON.parse(doc.getTextFileText());
      for (const row of rows) assert.equal(text.split(row).length, 2);
    } finally {
      doc.free();
    }
  }
});

for (const format of ["hwp", "hwpx"])
  test(format + " preserve fixed header and PNG", async () => {
    const doc = new HwpDocument(sample("hwpx"));
    const png = Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      "base64",
    );
    try {
      doc.createHeaderFooter(0, true, 0);
      doc.insertTextInHeaderFooter(0, true, 0, 0, 0, "가상 머리말");
      doc.insertPicture(0, 0, 0, "[]", png, 800, 800, 1, 1, "png", "가상 로고");
      const form = await inspect(format === "hwp" ? doc.exportHwp() : doc.exportHwpx());
      const output = unzipSync(await fill(form, ["2026-01-01", "한글", "내용"]));
      assert.deepEqual(Buffer.from(output["BinData/image1.png"]), png);
      assert.ok(strFromU8(output["Contents/section0.xml"]).includes("가상 머리말"));
    } finally {
      doc.free();
    }
  });

test("approved last row repeats only when requested", async () => {
  const form = await inspect(sample());
  for (const n of [0, 1, 20]) {
    const items = Array.from({ length: n }, (_, i) => "항목 " + i);
    const bytes = await fill(form, ["", "회의", items.join("\n")], 2);
    const xml = strFromU8(unzipSync(bytes)["Contents/section0.xml"]);
    assert.equal(xml.split("<hp:tr>").length - 1, 1 + Math.max(n, 1));
    for (const item of items) assert.ok(xml.includes(">" + item + "<"));
  }
  await assert.rejects(fill(form, ["", "회의", "가\n나"], 1));
});

test("Unicode survives field, cell and appendix", async () => {
  const form = await inspect(sample());
  const value = "검토 ✓ 📝 & <완료>\n" + "검토 ".repeat(40);
  const data = await fill(form, ["2026-01-01", "검토 ✓", value]);
  const d = new HwpDocument(data);
  try {
    assert.ok(JSON.parse(d.getTextFileUnicode()).replaceAll("\r", "").includes(value));
  } finally {
    d.free();
  }
});

test("hold encrypted, merged, hidden or damaged forms", async () => {
  const d = new HwpDocument(sample());
  try {
    for (const bytes of [
      d.exportHwpWithPassword("sample-password"),
      d.exportHwpxWithPassword("sample-password"),
      d.exportHwp().slice(0, 400),
    ])
      await assert.rejects(inspect(bytes));
  } finally {
    d.free();
  }
  const files = unzipSync(sample());
  const key = "Contents/section0.xml";
  const xml = strFromU8(files[key]);
  for (const bad of [
    xml.replace('rowSpan="1"', 'rowSpan="2"'),
    xml.replace("<hp:tr>", "<hp:tr><hp:tbl/>"),
    xml.replace("<hp:tr>", "<hp:tr><hp:hiddenComment/>"),
  ])
    await assert.rejects(inspect(zipSync({ ...files, [key]: strToU8(bad) })));
});

test("only overflow goes on an appendix when an approved cell fits the first line", async () => {
  const form = await inspect(sample());
  const data = await fill(form, ["2026-01-01", "회의", "첫 항목\n둘째 항목\n셋째 항목"], -1, { overflow: 2 });
  const xml = strFromU8(unzipSync(data)["Contents/section0.xml"]);
  const [table, after] = xml.split("</hp:tbl>");
  assert.ok(table.includes("첫 항목") && !table.includes("둘째 항목"));
  assert.ok(!after.includes("첫 항목") && after.includes("둘째 항목") && after.includes("셋째 항목"));
});
test("block protected rows, inconsistent coordinates and hidden content", async () => {
  const files = unzipSync(sample());
  const path = "Contents/section0.xml";
  const xml = strFromU8(files[path]);
  for (const [before, after] of [
    ["회의명", "결재"],
    ['rowAddr="0"', 'rowAddr="9"'],
    ['rowCnt="2"', 'rowCnt="5"'],
    ["<hp:tr>", "<hp:tr>가상 잔여 값"],
    ["<hp:tr>", '<hp:tr><hp:fieldEnd beginIDRef="9"/>'],
  ]) {
    assert.ok(xml.includes(before));
    await assert.rejects(inspect(zipSync({ ...files, [path]: strToU8(xml.replace(before, after)) })));
  }
});

test("font replacement requires explicit mapping and preserves approved original", async () => {
  const form = await inspect(sample());
  const from = form.fonts[0];
  const original = unzipSync(form.bytes)["Contents/header.xml"];
  const data = await fill(form, ["", "", ""], -1, { font: { from, to: "가상 글꼴" } });
  assert.ok(strFromU8(unzipSync(data)["Contents/header.xml"]).includes('face="가상 글꼴"'));
  assert.deepEqual(unzipSync(form.bytes)["Contents/header.xml"], original);
  await assert.rejects(fill(form, ["", "", ""], -1, { font: { from: "unknown", to: "x" } }));
});

test("reject changed prompts and protected fields", async () => {
  const files = unzipSync(sample("hwpx"));
  const key = "Contents/section0.xml";
  const xml = strFromU8(files[key]);
  for (const changed of [
    xml.replace("2:날짜", "6:PREV77"),
    xml.replace("HelpState:wstring:0:", "HelpState:wstring:6:PREV77"),
    xml.replace("</hp:parameters>", '<hp:stringParam name="Help">PREV77</hp:stringParam></hp:parameters>'),
    ...["서명", "서  명", "직인", "승인", "결재", "날인", "Signature"].map((s) => xml.replace('name="date"', 'name="' + s + '"')),
    xml.replace(">회의명<", ">서 명<"),
  ]) {
    assert.notEqual(changed, xml);
    await assert.rejects(inspect(zipSync({ ...files, [key]: strToU8(changed) })));
  }
});

test("approved repeated rows keep the overflow in order exactly once", async () => {
  const form = await inspect(sample());
  const long = "다음 회의에서 일정을 확인합니다.";
  for (const rows of [
    ["# 가상 운영 회의", "2026-12-21", long],
    [long, "", "종료"],
    Array.from({ length: 103 }, (_, i) => "항목" + i),
  ]) {
    const bytes = await fill(form, ["", "회의", rows.join("\n")], 2);
    const xml = strFromU8(unzipSync(bytes)["Contents/section0.xml"]);
    const parts = [...xml.matchAll(/<hp:t>([^<]+)<\/hp:t>/g)].map((m) => m[1]);
    assert.deepEqual(parts.filter((p) => rows.includes(p)), rows.filter(Boolean));
    assert.equal(parts.filter((p) => p === "별지 1").length, 1);
    assert.equal(xml.split("<hp:tr>").length - 1, 2 + Math.min(99, rows.indexOf(long) < 0 ? rows.length : rows.indexOf(long)));
  }
});
