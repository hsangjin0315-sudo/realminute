export { default as initForms, initSync as initFormsSync } from "@rhwp/core";
import { HwpDocument } from "@rhwp/core";
import { DOMParser, XMLSerializer, type Element, type Document } from "@xmldom/xmldom";
import { strFromU8, strToU8, unzipSync, zipSync } from "fflate";

export const engine = "0.3.1+rhwp.0.9.3";
const section = "Contents/section0.xml";
const logo = "BinData/image1.png";
const allowed = new Set([
  logo,
  "mimetype",
  "version.xml",
  "Contents/header.xml",
  section,
  "Preview/PrvText.txt",
  "Preview/PrvImage.png",
  "settings.xml",
  "META-INF/container.rdf",
  "Contents/content.hpf",
  "META-INF/container.xml",
  "META-INF/manifest.xml",
  "META-INF/rhwp-hwp5-origin",
  "META-INF/rhwp-byte-alpha",
]);
const limit = 8 * 1024 * 1024;
function check(ok: unknown, where: string): asserts ok {
  if (!ok) throw new Error(`${where} 확인에 실패해 중단했습니다. 빈 양식으로 다시 시도해 주세요.`);
}
export function sample(format: "hwp" | "hwpx" = "hwpx") {
  const d = HwpDocument.createEmpty();
  try {
    d.createBlankDocument();
    d.insertClickHereField(0, 0, 0, "날짜", "", "date", true);
    d.splitParagraph(0, 0, 2);
    const { paraIdx, controlIdx } = JSON.parse(d.createTable(0, 1, 0, 2, 2));
    d.insertTextInCell(0, paraIdx, controlIdx, 0, 0, 0, "회의명");
    d.insertTextInCell(0, paraIdx, controlIdx, 2, 0, 0, "회의록");
    return format === "hwp" ? d.exportHwp() : d.exportHwpx();
  } finally {
    d.free();
  }
}

function unpack(data: Uint8Array) {
  let size = 0;
  const seen = new Set<string>();
  const files = unzipSync(data, {
    filter: (f) => {
      size += f.originalSize;
      check(allowed.has(f.name) && !seen.has(f.name) && size <= limit, f.name);
      seen.add(f.name);
      return true;
    },
  });
  check(files.mimetype && strFromU8(files.mimetype) === "application/hwp+zip", "HWPX 형식");
  return files;
}
function parse(data: Uint8Array) {
  const xml = new TextDecoder("utf-8", { fatal: true }).decode(data);
  check(
    !/<!|<\?(?!xml )|encryption-data|:script|:memo|:hidden|:trackChange[ >]|:changeTracking|:hyperlink/i.test(xml),
    "숨은 정보 또는 암호",
  );
  return new DOMParser({ onError: () => check(false, "XML") }).parseFromString(xml, "application/xml");
}
const encode = (doc: Document) => strToU8(new XMLSerializer().serializeToString(doc));
const all = (root: Document | Element, name: string) => Array.from(root.getElementsByTagNameNS("*", name));
function checkLabel(label: string) {
  check(!/\(\s*인\s*\)/u.test(label.normalize("NFKC")), "날인 영역");
  const key = label.normalize("NFKC").replace(/[^\p{L}\p{N}]/gu, "");
  check(!/결재|서명|승인|직인|날인|로고|고정|도장|인감|logo|싸인|사인|sign|approv|seal|stamp/i.test(key), "결재 영역");
}

type Slot = { label: string; node: Element; position: string; prefix?: string; row?: Element };

function fixedGrid(table: Element) {
  if (Number(table.getAttribute("colCnt")) < 3) return false;
  return all(table, "t").every(node => {
    const value = node.textContent?.trim();
    return !value || value === "주요 내용";
  });
}

function paragraphs(doc: Document, clean: boolean) {
  const slots: Slot[] = [];
  const labels = new Set<Element>();
  const holds: {label:string; paragraph:number}[] = [];
  const ps = all(doc, "p");
  const indices = new Map(ps.map((p, i) => [p, i + 1]));
  for (const table of all(doc, "tbl").filter(fixedGrid)) {
    for (const p of all(table, "p")) {
      const headings = all(p, "t").filter(node => node.textContent?.trim());
      if (!headings.length) continue;
      check(headings.length === 1, "표 제목");
      holds.push({label: "주요 내용", paragraph: indices.get(p)!});
      labels.add(headings[0]);
    }
  }
  function simple(p?: Element) {
    if (!p || p.parentNode !== doc.documentElement || all(p, "run").length !== 1) return;
    if (all(p, "*").some(e => !["run","t","linesegarray","lineseg"].includes(e.localName ?? ""))) return;
    const ts = all(p, "t");
    if (ts.length === 1 && ts[0].parentNode === all(p,"run")[0] && !all(ts[0],"*").length) return ts[0];
  }
  function adjacent(p: Element, target: Element) {
    let sibling = p.nextSibling;
    while (sibling?.nodeType === 3 && !sibling.textContent?.trim()) sibling = sibling.nextSibling;
    return sibling === target &&
      ["pageBreak", "columnBreak", "sectionBreak"].every(key => {
        const flag = target.getAttribute(key);
        return flag === null || flag === "0" || flag === "false";
      });
  }
  for (const [i,p] of ps.entries()) {
    const t = simple(p);
    const text = t?.textContent ?? "";
    if (!t || !text.trim()) continue;
    const match = /^([\s○●□■ㅇ◦▪•※▶·-]*(회의명|회의일시|일시|장소|참석자|날짜|본문|안건|주요 내용)\s*([:：])?\s*)(.*)$/u.exec(text);
    if (!match) continue;
    const [,prefix,label,colon,value] = match;
    if (value && !colon) continue;
    checkLabel(text);
    check(!/[\r\n]/.test(text), "한 줄 항목");
    if (/\S\s*[:：]/u.test(value.replace(/\d[:：]\d\d/g, ""))) continue;
    if (colon) {
      const room = /^(?:[가-힣A-Za-z0-9]+(?:실|홀|센터|호|층|강당)|[A-Z]{1,3}(?:-?\d+)?|\d+)$/u;
      const clock = /^\d{1,2}:\d{2}$/u;
      const dateTime = /^\d{4}-\d{2}-\d{2}(?: \d{1,2}:\d{2})?$/u;
      const place = label === "장소" && room.test(value) &&
        !/회의명|회의일시|일시|장소|참석자|날짜|본문|안건|주요내용|안내|주의|유의|금지|불가|비고/u.test(value);
      const time = ["날짜", "일시", "회의일시"].includes(label) && (clock.test(value) || dateTime.test(value));
      if (value && !place && !time) {
        throw new Error("입력 범위가 불분명합니다. 이전 값과 안내문이 섞이지 않은 빈 양식을 선택해 주세요.");
      }
      if (clean) t.textContent = prefix;
      check(clean || !value, "남은 값");
      slots.push({label,node:t,prefix,position:(i+1)+"번 문단 · 콜론 뒤"});
    } else {
      labels.add(t);
      const next = simple(ps[i+1]);
      if (next && !next.textContent && adjacent(p, ps[i+1]) && label !== "안건") {
        slots.push({label,node:next,position:(i+2)+"번 문단 · "+label+" 바로 다음 빈칸"});
      } else holds.push({label, paragraph:i+1});
    }
  }
  return {slots, holds, labels};
}

function tableSlots(table: Element, index: number, labels: Set<Element>) {
  checkLabel(all(table,"t").map(t=>t.textContent).join(""));
  check(!all(table,"tbl").length && !all(table,"pic").length && !all(table,"fieldBegin").length, "표 안 개체");
  const rows = all(table,"tr");
  const width = Number(table.getAttribute("colCnt"));
  check(rows.length && String(rows.length) === table.getAttribute("rowCnt") &&
    Number.isInteger(width) && width > 0 && width * rows.length <= 10000, "표 행과 열");
  const used = new Set<number>();
  const slots: Slot[] = [];
  const fixed = fixedGrid(table);
  let merged = false;
  for (const [r,row] of rows.entries()) {
    const cells = all(row,"tc").map(cell => {
      const addr = all(cell,"cellAddr");
      const span = all(cell,"cellSpan");
      const ts = all(cell,"t");
      const flags = Array.from(cell.attributes).filter(a => a.localName?.toLowerCase() === "protect");
      check(flags.length === 1 && flags[0].name === "protect" &&
        (flags[0].value === "0" || flags[0].value === "false"), "표 셀의 보호 여부");
      check(addr.length === 1 && span.length === 1 &&
        addr[0].getAttribute("rowAddr") === String(r), "셀 주소와 보호");
      const col = Number(addr[0].getAttribute("colAddr"));
      const w = Number(span[0].getAttribute("colSpan"));
      const h = Number(span[0].getAttribute("rowSpan"));
      check([col,w,h].every(Number.isSafeInteger) && addr[0].getAttribute("colAddr") === String(col) &&
        col >= 0 && w >= 1 && h >= 1 && col+w <= width && r+h <= rows.length, "병합 범위");
      merged ||= w*h > 1;
      for (let y=r;y<r+h;y++) for (let x=col;x<col+w;x++) {
        const key = y*width+x;
        check(!used.has(key),"셀 겹침");
        used.add(key);
      }
      return {col,w,h,ts};
    });
    if (width === 1 || fixed) continue;
    check(cells.length % 2 === 0, "표 항목과 빈칸");
    for (let i=0;i<cells.length;i+=2) {
      const left=cells[i], right=cells[i+1];
      const label=left.ts[0]?.textContent?.trim();
      check(left.ts.length===1 && right.ts.length===1 && label && label.length<=40 &&
        left.col+left.w===right.col && left.h===right.h && !right.ts[0].textContent?.trim(), "표 항목 옆 빈칸");
      check(/\p{L}/u.test(label), "표 항목명");
      checkLabel(label);
      labels.add(left.ts[0]);
      slots.push({label,node:right.ts[0],position:
        "표 "+(index+1)+" · "+(r+1)+"행 "+(right.col+1)+"열 · 왼쪽 "+label+
        (left.w*left.h+right.w*right.h>2?" (병합)":"")});
    }
  }
  check(used.size===width*rows.length,"빈 셀 주소");
  if (!merged && width===2 && slots.length) slots.at(-1)!.row=rows.at(-1);
  return slots;
}

function locate(doc: Document) {
  const slots: Slot[] = [];
  const labels = new Set<Element>();
  const supported = new Set(
    "header pic orgSz curSz flip rotationInfo renderingInfo transMatrix scaMatrix rotMatrix imgRect pt0 pt1 pt2 pt3 imgClip imgDim img effects shapeComment sec autoNumFormat cellAddr cellMargin cellSpan cellSz colPr ctrl endNotePr fieldBegin fieldEnd footNotePr grid inMargin lineNumberShape lineseg linesegarray margin noteLine noteSpacing numbering offset outMargin p pageBorderFill pagePr parameters placement pos run secPr startNum stringParam subList sz t tbl tc tr visibility".split(
      " ",
    ),
  );
  for (const e of all(doc, "*")) check(supported.has(e.localName ?? ""), section + " " + e.nodeName);
  const beginnings = all(doc, "fieldBegin");
  check(
    beginnings.length === all(doc, "fieldEnd").length &&
      new Set(beginnings.map((e) => e.getAttribute("id"))).size === beginnings.length,
    "누름틀 연결",
  );
  for (const e of all(doc, "*")) {
    if (["t", "stringParam", "shapeComment"].includes(e.localName ?? "")) continue;
    for (let child = e.firstChild; child; child = child.nextSibling) {
      check(child.nodeType !== 3 || !child.textContent?.trim(), "숨은 본문");
    }
  }
  for (const header of all(doc, "header")) {
    check(!all(header, "tbl").length && !all(header, "fieldBegin").length, "머리말 개체");
    for (const t of all(header, "t")) labels.add(t);
  }
  check(all(doc, "stringParam").length === beginnings.length && all(doc, "parameters").length === beginnings.length, "누름틀 안내");
  for (const begin of beginnings) {
    const label = begin.getAttribute("name");
    const ctrl = begin.parentNode!;
    const end = ctrl.nextSibling;
    check(
      label &&
        begin.getAttribute("type") === "CLICK_HERE" &&
        end?.firstChild?.nodeName === "hp:fieldEnd" &&
        (end.firstChild as Element).getAttribute("beginIDRef") === begin.getAttribute("id"),
      "빈 누름틀",
    );
    checkLabel(label);
    const params = all(begin, "parameters");
    const commands = all(begin, "stringParam");
    check(
      params.length === 1 && params[0].getAttribute("name") === "" && params[0].getAttribute("cnt") === "1" &&
        commands.length === 1 && commands[0].parentNode === params[0] && commands[0].getAttribute("name") === "Command" &&
        commands[0].textContent === "Clickhere:set:44:Direction:wstring:2:날짜 HelpState:wstring:0:  ",
      "누름틀 안내",
    );
    const fieldParagraph = ctrl.parentNode?.parentNode as Element;
    check(fieldParagraph?.localName === "p" && fieldParagraph.parentNode === doc.documentElement, "본문 누름틀");
    checkLabel(fieldParagraph.textContent ?? "");
    const t = doc.createElementNS(begin.namespaceURI, "hp:t");
    ctrl.parentNode!.insertBefore(t, end);
    slots.push({ label, node: t, position: "누름틀 "+(slots.length+1)+" · "+label });
  }
  for (const [index,table] of all(doc,"tbl").entries()) slots.push(...tableSlots(table,index,labels));
  const body = paragraphs(doc,false);
  const bodyLabels = body.labels;
  slots.push(...body.slots);
  for (const slot of body.slots) labels.add(slot.node);
  for (const t of all(doc,"t")) {
    if (labels.has(t) || !t.textContent?.trim()) continue;
    check(bodyLabels.has(t), "본문에 남은 값");
  }
  check(slots.length > 0, "입력 위치");
  return slots;
}

function fitLine(cell: Element, lines: Element) {
  const table = cell.parentNode!.parentNode as Element;
  const margin = cell.getAttribute("hasMargin") === "1" ? all(cell, "cellMargin")[0] : all(table, "inMargin")[0];
  const [left, right] = ["left", "right"].map((side) => Number(margin?.getAttribute(side) ?? NaN));
  const width = Number(all(cell, "cellSz")[0]?.getAttribute("width"));
  const inner = width - left - right;
  const line = all(lines, "lineseg")[0];
  const glyph = Number(line.getAttribute("vertsize"));
  const size = inner - (inner % 4);
  check(
    Number.isSafeInteger(inner) && left >= 0 && right >= 0 &&
      width <= Number(all(table, "sz")[0]?.getAttribute("width")) &&
      all(cell, "subList")[0]?.getAttribute("textDirection") === "HORIZONTAL" &&
      size >= glyph && [...(cell.textContent ?? "").trim()].length * glyph <= size,
    "셀 줄 배치",
  );
  line.setAttribute("horzsize", String(size));
}

function dropOverflowingLine(text: Element, dropped: Set<Element>) {
  const paragraph = text.parentNode!.parentNode as Element;
  const lines = all(paragraph, "linesegarray").find((e) => e.parentNode === paragraph);
  const line = lines && all(lines, "lineseg")[0];
  if (!line) return;
  const shown = all(paragraph, "t").filter((t) => t.parentNode!.parentNode === paragraph)
    .map((t) => t.textContent).join("");
  if ([...shown].length * Number(line.getAttribute("textheight")) <= Number(line.getAttribute("horzsize"))) return;
  paragraph.removeChild(lines);
  dropped.add(paragraph);
}

async function hash(bytes: Uint8Array) {
  return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes.slice())), (v) =>
    v.toString(16).padStart(2, "0"),
  ).join("");
}
function pack(files: ReturnType<typeof unpack>) {
  return zipSync({ mimetype: files.mimetype, ...files }, { level: 0 });
}
function convert(input: Uint8Array) {
  const doc = new HwpDocument(input);
  try {
    const info = JSON.parse(doc.getDocumentInfo());
    check(
      doc.getSourceFormat() === "hwp" &&
        info.version.startsWith("5.") &&
        !info.encrypted &&
        info.sectionCount === 1,
      "HWP 5.x",
    );
    check(JSON.parse(doc.getValidationWarnings()).count === 0, "원본 구조");
    check(
      JSON.parse(doc.getObjects()).every((o: { kind: string }) => o.kind === "table" || o.kind === "picture"),
      "그림 또는 개체",
    );
    const output = doc.exportHwpxWithReport();
    try {
      check(JSON.parse(output.contentLoss()).count === 0, "변환 손실");
      const bytes = output.takeBytes();
      const copy = new HwpDocument(bytes);
      try {
        for (const obj of JSON.parse(doc.getObjects())) {
          if (obj.kind !== "picture") continue;
          const original = doc.getControlImageData(0, obj.para, "[]", obj.controlIndex);
          const after = copy.getControlImageData(0, obj.para, "[]", obj.controlIndex);
          check(
            original.length > 0 && original.length === after.length && original.every((b, i) => b === after[i]),
            "그림 보존",
          );
        }
        check(
          copy.getTextFileUnicode() === doc.getTextFileUnicode() &&
            copy.getObjects() === doc.getObjects() &&
            copy.getFieldList() === doc.getFieldList(),
          "변환 전후 내용",
        );
      } finally {
        copy.free();
      }
      return bytes;
    } finally {
      output.free();
    }
  } finally {
    doc.free();
  }
}
export async function inspect(input: Uint8Array) {
  check(input.length <= limit, "파일 크기");
  const format = input[0] === 0xd0 ? "hwp" : "hwpx";
  const files = unpack(format === "hwp" ? convert(input) : input);
  for (const name of [
    "Contents/header.xml",
    section,
    "Contents/content.hpf",
    "META-INF/container.xml",
    "version.xml",
  ])
    check(files[name], name);
  delete files["Preview/PrvImage.png"];
  delete files["META-INF/rhwp-hwp5-origin"];
  delete files["META-INF/rhwp-byte-alpha"];
  files["Preview/PrvText.txt"] = new Uint8Array();
  for (const [name, data] of Object.entries(files)) {
    if (!/\.(xml|hpf|rdf)$/.test(name)) continue;
    const doc = parse(data);
    for (const el of all(doc, "*")) {
      const link = el.getAttribute("href") || el.getAttribute("full-path");
      if (link) check(allowed.has(link), "외부 참조");
    }
    if (name === "Contents/content.hpf") {
      for (const tag of ["title", "meta", "creator", "description", "subject"])
        for (const e of all(doc, tag)) e.textContent = "";
      files[name] = encode(doc);
    }
  }
  const doc = parse(files[section]);
  for (const comment of all(doc, "shapeComment")) comment.textContent = "";
  for (const el of all(doc, "*")) {
    check(!el.getAttribute("href") && !el.getAttribute("hidden"), "숨은 객체 또는 외부 참조");
  }
  const pictures = all(doc, "pic");
  const image = files[logo];
  check(pictures.length === (image ? 1 : 0) && all(doc, "img").length === pictures.length, "그림 수");
  if (image) {
    check(all(pictures[0], "img")[0]?.getAttribute("binaryItemIDRef") === "image1", "그림 참조");
    const view = new DataView(image.buffer, image.byteOffset, image.byteLength);
    check(view.getUint32(0) === 0x89504e47 && view.getUint32(4) === 0x0d0a1a0a, "PNG 형식");
    let offset = 8;
    while (offset < image.length) {
      const tag = strFromU8(image.slice(offset + 4, offset + 8));
      check(["IHDR", "IDAT", "PLTE", "tRNS", "IEND"].includes(tag), "그림의 숨은 정보");
      offset += view.getUint32(offset) + 12;
      if (tag === "IEND") break;
    }
    check(offset === image.length, "그림 크기");
  }
  const fixed = all(doc, "header").map((h) => h.textContent ?? "");
  const fonts = Array.from(
    new Set(
      all(parse(files["Contents/header.xml"]), "font")
        .map((f) => f.getAttribute("face"))
        .filter((face): face is string => !!face),
    ),
  );
  const exemplar = parse(unpack(sample())[section]);
  const model = all(exemplar, "tc")[0];
  for (const cell of all(doc, "tc")) {
    if (all(cell, "linesegarray").length) continue;
    const para = all(cell, "p")[0];
    check(
      para &&
        all(cell, "p").length === 1 &&
        ["run", "p"].every((name, i) => {
          const key = ["charPrIDRef", "paraPrIDRef"][i];
          return all(cell, name)[0]?.getAttribute(key) === all(model, name)[0].getAttribute(key);
        }),
      "셀 줄 배치",
    );
    const lines = doc.importNode(all(model, "linesegarray")[0], true) as Element;
    if (all(cell, "cellSz")[0]?.getAttribute("width") !== all(model, "cellSz")[0].getAttribute("width"))
      fitLine(cell, lines);
    para.appendChild(lines);
  }
  const {holds} = paragraphs(doc,true);
  files[section] = encode(doc);
  const slots = locate(parse(files[section])).map(({ label, row, position }) => ({ label, position, repeatable: !!row }));
  const bytes = pack(files);
  return {
    bytes,
    format,
    slots,
    holds,
    fixed,
    fonts,
    hasLogo: !!image,
    digest: await hash(bytes),
    source: await hash(input),
    engine,
    inlinePolicy: "bounded",
  };
}
export type Form = Awaited<ReturnType<typeof inspect>>;

function checkInlinePolicy(form: Form, targets: Slot[]) {
  if (targets.some(target => target.prefix) && (form.engine !== engine || form.inlinePolicy !== "bounded")) {
    throw new Error("이전 양식은 문단의 안내문 보존 여부를 확인할 수 없습니다. 원본을 다시 등록해 주세요.");
  }
}

export async function fill(
  form: Form,
  values: string[],
  repeat = -1,
  options: { overflow?: number; font?: { from: string; to: string } } = {},
) {
  const bytes = form.bytes.slice();
  check(form.engine === engine && (await hash(bytes)) === form.digest, "양식 버전");
  const files = unpack(bytes);
  const doc = parse(files[section]);
  const slots = locate(doc);
  checkInlinePolicy(form, slots);
  check(values.length === slots.length && form.slots.length === slots.length, "연결 개수");
  check(Number.isInteger(repeat) && (repeat === -1 || slots[repeat]?.row), "반복 행");
  if (options.font) {
    const { from, to } = options.font;
    const header = parse(files["Contents/header.xml"]);
    const fonts = all(header, "font").filter((f) => f.getAttribute("face") === from);
    check(fonts.length && to.trim() && to.length < 128 && !/[<>\x00-\x1F]/.test(to), "대체 글꼴");
    fonts.forEach((font) => font.setAttribute("face", to));
    files["Contents/header.xml"] = encode(header);
  }
  const split = new Map<number, string[]>();
  const dropped = new Set<Element>();
  check(options.overflow === undefined || (repeat === -1 && slots[options.overflow]?.row), "별지 위치");
  let appendix = 0;
  slots.forEach(({ node, label, position, prefix = "" }, i) => {
    check(
      form.slots[i].label === label && form.slots[i].position === position && typeof values[i] === "string" && !/[\x00-\x08\x0b-\x1f]/.test(values[i]),
      label,
    );
    const value = values[i];
    const rest = value.split("\n");
    let marker: string;
    if (i === repeat) {
      const row = slots[i].row!;
      const table = row.parentNode as Element;
      const firstLong = rest.findIndex((line) => line.length > 14);
      const cutoff = firstLong < 0 ? rest.length : firstLong;
      const lines = rest.splice(0, Math.min(cutoff, cutoff < rest.length || rest.length > 100 ? 99 : 100));
      marker = rest.length ? "별지 " + ++appendix : "";
      if (marker) lines.push(marker);
      const count = all(table, "tr").length;
      const size = all(table, "sz")[0];
      const height = Number(size?.getAttribute("height"));
      check(height > 0 && count === Number(table.getAttribute("rowCnt")), "표 크기");
      node.textContent = lines[0];
      lines.slice(1).forEach((line, j) => {
        const clone = row.cloneNode(true) as Element;
        for (const addr of all(clone, "cellAddr")) addr.setAttribute("rowAddr", String(count + j));
        const text = all(clone, "t")[1];
        text.textContent = line;
        dropOverflowingLine(text, dropped);
        table.insertBefore(clone, all(table, "tr").at(-1)!.nextSibling);
      });
      dropOverflowingLine(node, dropped);
      if (lines.length > 1) {
        table.setAttribute("rowCnt", String(count + lines.length - 1));
        const rowHeight = Math.max(...all(row, "cellSz").map((cell) => Number(cell.getAttribute("height"))));
        check(rowHeight > 0, "행 높이");
        size.setAttribute("height", String(height + (lines.length - 1) * rowHeight));
      }
      if (!rest.length) return;
    } else {
      if (value.length <= 14 && !value.includes("\n")) {
        node.textContent = prefix + value;
        dropOverflowingLine(node, dropped);
        return;
      }
      marker = "별지 " + ++appendix;
      if (options.overflow === i && rest.length > 1 && rest[0].length > 0 && rest[0].length <= 14) {
        node.textContent = rest.shift()!;
        split.set(i, [node.textContent, rest.join("\n")]);
      } else node.textContent = prefix + marker;
      dropOverflowingLine(node, dropped);
    }
    const scratch = HwpDocument.createEmpty();
    try {
      scratch.createBlankDocument();
      const lines = [marker + " · " + label, ...rest];
      check(lines.length <= 2000 && value.length <= 100000, "별지 길이");
      lines.forEach((line, n) => {
        scratch.splitParagraph(0, n, n ? lines[n - 1].length : 0);
        if (line) scratch.insertText(0, n + 1, 0, line);
      });
      const pages = parse(unpack(scratch.exportHwpx())[section]);
      const paragraphs = all(pages, "p").slice(1);
      check(paragraphs.length === lines.length, "별지 문단");
      paragraphs.forEach((p, n) => {
        p.setAttribute("id", "2147483648");
        p.setAttribute("pageBreak", n === 0 ? "1" : "0");
        doc.documentElement!.appendChild(doc.importNode(p, true));
      });
    } finally {
      scratch.free();
    }
  });
  files[section] = encode(doc);
  const output = pack(files);
  const reopened = unpack(output);
  for (const [name, data] of Object.entries(files))
    check(reopened[name].length === data.length && data.every((v, i) => reopened[name][i] === v), name);
  const copy = new HwpDocument(output);
  try {
    const { count, warnings } = JSON.parse(copy.getValidationWarnings());
    check(
      count === dropped.size && warnings.every((w: { kind: string }) => w.kind === "LinesegArrayEmpty"),
      "출력 구조",
    );
    const text = JSON.parse(copy.getTextFileUnicode()).replaceAll("\r", "");
    values.forEach((v, i) => {
      if (split.has(i))
        check(
          split.get(i)!.every((piece) => text.includes(piece)),
          "별지 내용",
        );
      else if (i !== repeat) check(text.includes(v), "출력 내용");
      else for (const line of v.split("\n")) check(text.includes(line), "반복 값");
    });
  } finally {
    copy.free();
  }
  return output;
}

export async function restorePositions(form: Form) {
  const legacy = form.engine === "0.2.1+rhwp.0.9.3";
  const previous = form.engine === "0.3.0+rhwp.0.9.3";
  check(legacy || previous || form.engine === engine, "양식 버전");
  const bytes = form.bytes.slice();
  check((await hash(bytes)) === form.digest, "기존 양식");
  const targets = locate(parse(unpack(bytes)[section]));
  checkInlinePolicy(form, targets);
  check(targets.length === form.slots.length && targets.every((slot, i) => {
    const stored = form.slots[i];
    return slot.label === stored.label && !!slot.row === stored.repeatable &&
      (legacy || slot.position === stored.position);
  }), "기존 연결");
  if (!legacy) return { ...form, bytes, engine };
  const verified = await inspect(bytes);
  return { ...verified, source: form.source, format: form.format };
}
