import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { caretAfter, openInfoSync, stepInfo, type InfoField, type InfoUnit } from "./info-sync.ts";
import { editOf } from "./text-merge.ts";
import { MINUTES_TITLE, PROJECTS, PROJECT_ETC, createInfoServer, createWorld, projectCodec, type InfoValues, type ServerOptions, type World } from "./info-sync-fake.ts";

const BASE: InfoValues = {
  title: "주간 회의", venue: "3층 회의실", agenda: "예산 검토", meeting_purpose: "auto", author_model: "spark",
  participants: { text: "Example Org: Kim", status: "" },
  project: { project: "사업A", project_source: "etc", project_id: "" },
};

function world(init: Partial<InfoValues> = {}, ids = ["A", "B"], opts: ServerOptions = {}): World {
  const w = createWorld({ ...BASE, ...init }, ids, opts);
  for (const s of w.screens) { w.open(s); w.arrive(s); w.answer(s); }
  return w;
}
const scr = (w: World, id: string) => w.screen(id).sync!.screen;
const type = (w: World, id: string, field: InfoField, value: string, extra: { selection?: [number, number]; caret?: number } = {}) =>
  w.step(w.screen(id), { t: "input", field, value, ...extra });
const due = (w: World, id: string) => w.step(w.screen(id), { t: "due" });
const nth = (w: World, id: string, kind: string, arrived: boolean) => {
  const list = w.screen(id).http.filter((r) => r.arrived === arrived);
  const i = list.findIndex((r) => r.kind === kind);
  assert.ok(i >= 0, `${id} has a ${arrived ? "answered" : "pending"} ${kind}`);
  return i;
};
const land = (w: World, id: string, kind = "write") => w.arrive(w.screen(id), nth(w, id, kind, false));
const reply = (w: World, id: string, kind = "write") => w.answer(w.screen(id), nth(w, id, kind, true));
const save = (w: World, id: string) => { due(w, id); land(w, id); reply(w, id); };
const retainedText = (w: World, id: string) => w.screen(id).retained.map((r) => Object.values(r.changes).join("|")).join("||");
const converged = (w: World) => {
  w.settle();
  for (const s of w.screens) if (s.sync) assert.equal(s.sync.screen.title.trim(), w.srv.units.title, `${s.id} title converged`);
};

describe("edit positions from input events", () => {
  it("backspace, forward delete, selection replace and paste over a selection give the exact splice", () => {
    assert.deepEqual(editOf("abc", "ab", [3, 3], 2), { index: 2, remove: 1, insert: "" });
    assert.deepEqual(editOf("abc", "ac", [1, 1], 1), { index: 1, remove: 1, insert: "" });
    assert.deepEqual(editOf("abab", "aab", [0, 2], 1), { index: 0, remove: 2, insert: "a" });
    assert.deepEqual(editOf("x--y", "x-\n-\n-y", [1, 3], 6), { index: 1, remove: 2, insert: "-\n-\n-" });
  });
  it("typing one of a run of the same letter is placed at the caret, not by comparison (A13)", () => {
    assert.deepEqual(editOf("ㅋㅋ", "ㅋㅋㅋ", undefined, 1), { index: 0, remove: 0, insert: "ㅋ" });
    assert.deepEqual(editOf("ㅋㅋ", "ㅋㅋㅋ", [0, 0], 1), { index: 0, remove: 0, insert: "ㅋ" });
  });
  it("falls back to comparison when the caret does not fit the values", () => {
    assert.deepEqual(editOf("abc", "abXc", undefined, 0), { index: 2, remove: 0, insert: "X" });
  });
  it("moves the caret of the field being typed in when its value changes (rule 9)", () => {
    assert.deepEqual(caretAfter("주간 회의", "[서버]주간 회의", 5, 5), [9, 9]);
    assert.deepEqual(caretAfter("주간 회의", "주간 회의[서버]", 2, 2), [2, 2]);
    assert.deepEqual(caretAfter("abcdef", "abef", 4, 5), [2, 3]);
  });
});

describe("A: one person's input shapes", () => {
  it("A1-A3: appended, inserted and prefixed text saves and survives another person's change elsewhere", () => {
    const w = world();
    type(w, "A", "title", "주간 회의 끝", { caret: 7 });
    type(w, "A", "title", "주간 중간 회의 끝", { caret: 6 });
    type(w, "A", "title", "앞 주간 중간 회의 끝", { caret: 2 });
    w.srv.outside("title", "주간 회의 [AI]");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.title, "앞 주간 중간 회의 끝 [AI]");
    converged(w);
  });
  it("A4-A6: deleting a letter, a word, a range and typing over a selection keep the other person's insert", () => {
    const w = world({ agenda: "예산 검토 일정 확인 보고" });
    type(w, "A", "agenda", "예산 검 일정 확인 보고", { caret: 4 });
    type(w, "A", "agenda", "예산 검 확인 보고", { selection: [4, 7], caret: 4 });
    type(w, "A", "agenda", "예산 검 확인 결과", { selection: [8, 10], caret: 10 });
    w.srv.outside("agenda", "[B]예산 검토 일정 확인 보고");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.agenda, "[B]예산 검 확인 결과");
  });
  it("A7: a pasted block, over a selection, and one over the limit is refused without a resend loop", () => {
    const w = world();
    const block = "\nExample Org: Lee\nExample Org: Park";
    type(w, "A", "participantsText", "Example Org: Kim" + block, { selection: [16, 16], caret: 16 + block.length });
    save(w, "A");
    assert.equal((w.srv.units.participants as { text: string }).text, "Example Org: Kim" + block);
    type(w, "A", "participantsText", "Example Org: Kim\nExample Org: Choi\nExample Org: Park", { selection: [17, 33], caret: 34 });
    save(w, "A");
    assert.equal((w.srv.units.participants as { text: string }).text, "Example Org: Kim\nExample Org: Choi\nExample Org: Park");
    const huge = "x".repeat(2001);
    type(w, "A", "participantsText", huge, { selection: [0, 51], caret: 2001 });
    save(w, "A");
    assert.deepEqual(w.screen("A").refused, [{ unit: "participants", reason: "invalid" }]);
    assert.equal(scr(w, "A").participantsText, huge, "the refused input stays on screen");
    assert.equal(stepInfo(w.screen("A").sync!, { t: "due" }).send, null, "no automatic resend");
  });
  it("A8: cut and a drag inside the field (two splices) merge with an insert elsewhere", () => {
    const w = world({ venue: "3층 큰 회의실" });
    w.step(w.screen("A"), { t: "input", field: "venue", value: "큰 3층 회의실", splices: [{ index: 3, remove: 2, insert: "" }, { index: 0, remove: 0, insert: "큰 " }] });
    w.srv.outside("venue", "3층 큰 회의실 B동");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.venue, "큰 3층 회의실 B동");
  });
  it("A9: select all and replace, or clear, against another person's insert goes to the retention notice", () => {
    const w = world();
    type(w, "A", "title", "", { selection: [0, 5], caret: 0 });
    w.srv.outside("title", "주간 회의 [AI]");
    save(w, "A");
    assert.equal(w.srv.units.title, "주간 회의 [AI]");
    assert.equal(scr(w, "A").title, "주간 회의 [AI]");
    assert.equal(w.screen("A").retained.length, 1);
    assert.equal(w.screen("A").retained[0].changes.title, "");
  });
  it("A11: Korean composition defers the save and server values until it ends", () => {
    const w = world();
    const a = w.screen("A");
    w.step(a, { t: "compose", field: "title", on: true });
    type(w, "A", "title", "주간 ㄱ회의", { caret: 4 });
    assert.equal(stepInfo(a.sync!, { t: "due" }).send, null, "no save while composing");
    w.srv.outside("title", "주간 회의 [AI]");
    w.settle();
    assert.equal(scr(w, "A").title, "주간 ㄱ회의", "server value waits for the composition");
    assert.ok(w.screen("A").sync!.units.title.held, "the read was held");
    type(w, "A", "title", "주간 가회의", { caret: 4 });
    w.step(a, { t: "compose", field: "title", on: false });
    assert.equal(scr(w, "A").title, "주간 가회의 [AI]");
    w.settle();
    assert.equal(w.srv.units.title, "주간 가회의 [AI]");
  });
  it("A13: deleting one of repeated letters next to the other person's insert keeps both edits exact", () => {
    const w = world({ agenda: "ㅋㅋㅋ---ㅋㅋㅋ" });
    type(w, "A", "agenda", "ㅋㅋㅋ--ㅋㅋㅋ", { caret: 4 });
    w.srv.outside("agenda", "ㅋㅋㅋ---ㅋㅋㅋ!");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.agenda, "ㅋㅋㅋ--ㅋㅋㅋ!");
  });
  it("A14: trailing spaces are not unsaved, blank lines and CRLF reach the server cleaner", () => {
    const w = world();
    type(w, "A", "title", "주간 회의 ", { caret: 6 });
    assert.equal(stepInfo(w.screen("A").sync!, { t: "due" }).send, null, "a trailing space is not a change");
    type(w, "A", "participantsText", "Example Org: Kim\r\n\r\nExample Org: Lee  ", { caret: 36 });
    save(w, "A");
    assert.equal((w.srv.units.participants as { text: string }).text, "Example Org: Kim\r\n\r\nExample Org: Lee");
    w.step(w.screen("A"), { t: "blur" });
    assert.equal(scr(w, "A").participantsText, "Example Org: Kim\r\n\r\nExample Org: Lee  ", "the same text minus outer spaces is not replaced");
  });
  it("A15: an emoji next to the other person's edit is not split", () => {
    const w = world({ title: "👍회의" });
    type(w, "A", "title", "👍회의👍", { caret: 5 });
    w.srv.outside("title", "[B]👍회의");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.title, "[B]👍회의👍");
  });
  it("A16: project pick and etc text, participants text and the planned status are one unit each", () => {
    const w = world();
    type(w, "A", "projectValue", "p1");
    type(w, "B", "projectEtc", "사업A 2단계", { caret: 7 });
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.deepEqual(w.srv.units.project, { project: "사업 하나", project_source: "fixed", project_id: "p1" }, "the later pick wins");
    type(w, "A", "participantsStatus", "planned");
    type(w, "B", "participantsText", "Example Org: Kim, Lee", { caret: 21 });
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.deepEqual(w.srv.units.participants, { text: "Example Org: Kim, Lee", status: "planned" });
    w.settle();
    assert.equal(scr(w, "B").participantsStatus, "planned");
    assert.equal(scr(w, "B").projectValue, "p1");
  });
  it("A16: project options that load after opening do not turn a fixed project into an etc save", () => {
    let options: typeof PROJECTS = [];
    const srv = createInfoServer({ ...BASE, project: { project: "사업 하나", project_source: "fixed", project_id: "p1" } }, {}, () => {});
    const read = srv.read();
    const sync = openInfoSync({ sid: "sid-demo", prefix: "A1", codec: projectCodec(() => options), info: read.info, rev: read.info_rev });
    options = PROJECTS;
    assert.equal(stepInfo(sync, { t: "due" }).send, null);
    assert.equal(stepInfo(sync, { t: "blur" }).send, null);
  });
  it("A16: choosing etc and typing on an empty project sends the etc text", () => {
    const w = world({ project: { project: "", project_source: "", project_id: "" } });
    type(w, "A", "projectValue", PROJECT_ETC);
    assert.equal(stepInfo(w.screen("A").sync!, { t: "due" }).send, null, "etc with no text is the same empty project");
    type(w, "A", "projectEtc", "새 사업", { caret: 4 });
    save(w, "A");
    assert.deepEqual(w.srv.units.project, { project: "새 사업", project_source: "etc", project_id: "" });
    w.step(w.screen("A"), { t: "blur" });
    assert.equal(scr(w, "A").projectValue, PROJECT_ETC);
  });
});

describe("B: two people change the same field between saves", () => {
  const pairs: [string, number, number, string][] = [
    ["front and end", 0, 5, "[A]주간 회의[B]"], ["middle and front", 2, 0, "[B]주간[A] 회의"], ["end and middle", 5, 3, "주간 [B]회의[A]"],
  ];
  for (const [name, at, bt, want] of pairs) {
    it(`B1: ${name}`, () => {
      const w = world();
      const t = scr(w, "A").title;
      type(w, "A", "title", t.slice(0, at) + "[A]" + t.slice(at), { caret: at + 3 });
      type(w, "B", "title", t.slice(0, bt) + "[B]" + t.slice(bt), { caret: bt + 3 });
      save(w, "A");
      save(w, "B");
      w.settle();
      assert.equal(w.srv.units.title, want);
      assert.equal(scr(w, "A").title, want);
      assert.equal(scr(w, "B").title, want);
    });
  }
  it("B2: inserts at the same place keep both", () => {
    const w = world();
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    type(w, "B", "title", "주간 회의[B]", { caret: 8 });
    save(w, "A");
    save(w, "B");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의[B][A]");
  });
  it("B3, B5: typing inside a range the other person deleted or replaced goes to the retention notice", () => {
    const w = world({ agenda: "예산 검토 일정 확인" });
    type(w, "A", "agenda", "예산 확인", { selection: [3, 9], caret: 3 });
    type(w, "B", "agenda", "예산 검토[B] 일정 확인", { caret: 8 });
    save(w, "A");
    save(w, "B");
    assert.equal(w.srv.units.agenda, "예산 확인");
    assert.equal(scr(w, "B").agenda, "예산 확인");
    assert.equal(retainedText(w, "B"), "예산 검토[B] 일정 확인");
  });
  it("B5: a replaced selection that only touches the other person's insert also goes to retention", () => {
    const w = world({ agenda: "가나다라" });
    type(w, "A", "agenda", "가X라", { selection: [1, 3], caret: 2 });
    type(w, "B", "agenda", "가나다[B]라", { caret: 6 });
    save(w, "A");
    save(w, "B");
    assert.equal(w.srv.units.agenda, "가X라");
    assert.equal(retainedText(w, "B"), "가나다[B]라");
  });
  it("B4: editing inside a block the other person pasted, after it arrived, merges with their next edit", () => {
    const w = world();
    type(w, "B", "participantsText", "Example Org: Kim\nExample Org: Lee\nExample Org: Park", { caret: 50 });
    save(w, "B");
    w.settle();
    type(w, "A", "participantsText", "Example Org: Kim\nExample Org: Lee, Choi\nExample Org: Park", { caret: 39 });
    type(w, "B", "participantsText", "Example Org: Kim\nExample Org: Lee\nExample Org: Park\nExample Org: Han", { caret: 67 });
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.equal((w.srv.units.participants as { text: string }).text, "Example Org: Kim\nExample Org: Lee, Choi\nExample Org: Park\nExample Org: Han");
  });
  it("B6: a full replace against a partial edit goes to retention", () => {
    const w = world();
    type(w, "A", "title", "새 제목", { selection: [0, 5], caret: 4 });
    type(w, "B", "title", "주간[B] 회의", { caret: 5 });
    save(w, "B");
    save(w, "A");
    assert.equal(w.srv.units.title, "주간[B] 회의");
    assert.equal(retainedText(w, "A"), "새 제목");
  });
  it("B7: both typing the same text does not duplicate it", () => {
    const w = world();
    type(w, "A", "title", "주간 회의록", { caret: 6 });
    type(w, "B", "title", "주간 회의록", { caret: 6 });
    save(w, "A");
    save(w, "B");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의록");
    assert.equal(w.screen("B").retained.length, 0);
  });
  it("B8: one person changes two places in one save, the other one place outside both", () => {
    const w = world({ agenda: "하나 둘 셋 넷 다섯" });
    type(w, "A", "agenda", "[A]하나 둘 셋 넷 다섯", { caret: 3 });
    type(w, "A", "agenda", "[A]하나 둘 셋 넷 다섯[A]", { caret: 17 });
    type(w, "B", "agenda", "하나 둘 [B]셋 넷 다섯", { caret: 8 });
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.agenda, "[A]하나 둘 [B]셋 넷 다섯[A]");
  });
  it("B9: different fields never interfere", () => {
    const w = world();
    type(w, "A", "title", "주간 회의 A", { caret: 7 });
    type(w, "B", "venue", "3층 회의실 B", { caret: 8 });
    type(w, "B", "meetingPurpose", "research");
    save(w, "A");
    save(w, "B");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의 A");
    assert.equal(w.srv.units.venue, "3층 회의실 B");
    assert.equal(w.srv.units.meeting_purpose, "research");
    assert.equal(w.screen("A").retained.length + w.screen("B").retained.length, 0);
    assert.equal(scr(w, "A").venue, "3층 회의실 B");
  });
  it("B10: three screens", () => {
    const w = world({}, ["A", "B", "C"]);
    type(w, "A", "title", "[A]주간 회의", { caret: 3 });
    type(w, "B", "title", "주간[B] 회의", { caret: 5 });
    type(w, "C", "title", "주간 회의[C]", { caret: 8 });
    save(w, "C");
    save(w, "A");
    save(w, "B");
    w.settle();
    for (const id of ["A", "B", "C"]) assert.equal(scr(w, id).title, "[A]주간[B] 회의[C]");
  });
  it("B: a choice keeps my pick and resends it (later pick wins)", () => {
    const w = world();
    type(w, "A", "authorModel", "opus");
    w.srv.outside("author_model", "spark");
    type(w, "B", "meetingPurpose", "advisory");
    type(w, "A", "meetingPurpose", "progress");
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.meeting_purpose, "progress");
    assert.equal(w.srv.units.author_model, "opus");
    assert.equal(scr(w, "B").meetingPurpose, "progress");
  });
});

describe("C: lag and connection", () => {
  it("C1: editing the start, middle and end of text another person saved earlier", () => {
    const w = world();
    type(w, "B", "agenda", "예산 검토 및 일정", { caret: 9 });
    save(w, "B");
    w.settle();
    type(w, "A", "agenda", "[A]예산 검토 및 일정", { caret: 3 });
    type(w, "A", "agenda", "[A]예산 검토[A] 및 일정", { caret: 11 });
    type(w, "B", "agenda", "예산 검토 및 일정[B]", { caret: 12 });
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.agenda, "[A]예산 검토[A] 및 일정[B]");
    assert.equal(scr(w, "B").agenda, w.srv.units.agenda);
  });
  it("C2: a screen that opens while another save lands catches up through the signal", () => {
    const w = createWorld(BASE, ["A", "B"]);
    const [a, b] = w.screens;
    w.open(a); w.arrive(a); w.answer(a);
    w.open(b); w.arrive(b);
    type(w, "A", "title", "주간 회의 A", { caret: 7 });
    save(w, "A");
    w.answer(b);
    assert.equal(scr(w, "B").title, "주간 회의", "B opened on the read before A's save");
    w.settle();
    assert.equal(scr(w, "B").title, "주간 회의 A");
  });
  it("C3: a lost response is retried with the same write id and is not applied twice", () => {
    const w = world();
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    due(w, "A");
    land(w, "A");
    const body = w.screen("A").http[0].body!;
    w.lose(w.screen("A"));
    assert.equal(w.srv.units.title, "주간 회의[A]");
    w.deliver(w.screen("B"));
    land(w, "B", "read");
    reply(w, "B", "read");
    type(w, "B", "title", "[B]주간 회의[A]", { caret: 3 });
    save(w, "B");
    const a = w.screen("A");
    w.fire(a, a.timers.findIndex((t) => t.kind === "retry"));
    const retry = a.http.find((r) => r.kind === "write")!;
    assert.deepEqual(retry.body, body, "the same request again");
    land(w, "A");
    assert.equal((retry.response!.data as { info_results: { title: { status: string } } }).info_results.title.status, "landed");
    w.settle();
    assert.equal(w.srv.units.title, "[B]주간 회의[A]", "the retry answered landed and kept B's later change");
    assert.equal(scr(w, "A").title, "[B]주간 회의[A]");
    assert.equal(body.info_cas.title!.write, "A1-1");
  });
  it("C3: 5xx retries with the same id, 4xx does not", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "venue", "4층", { selection: [0, 6], caret: 2 });
    due(w, "A");
    w.fail(a, 0, 503);
    assert.equal(a.timers.filter((t) => t.kind === "retry").length, 1);
    w.fire(a, a.timers.findIndex((t) => t.kind === "retry"));
    assert.equal(a.http.find((r) => r.kind === "write")!.body!.info_cas.venue!.write, "A1-1");
    w.fail(a, 0, 412);
    assert.deepEqual(a.refused, [{ unit: "venue", reason: 412 }]);
    assert.equal(a.sync!.units.venue.sending, null);
    assert.equal(stepInfo(a.sync!, { t: "due" }).send, null, "412 is not retried");
  });
  it("C4: typing while the socket is down, then reconnecting, reads and merges", () => {
    const w = world();
    w.drop(w.screen("A"));
    type(w, "B", "title", "[B]주간 회의", { caret: 3 });
    save(w, "B");
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    assert.equal(w.screen("A").inbox.length, 0, "A missed the signal");
    w.hello(w.screen("A"));
    w.settle();
    assert.equal(w.srv.units.title, "[B]주간 회의[A]");
    assert.equal(scr(w, "A").title, "[B]주간 회의[A]");
  });
  it("C6: leaving with unsent and in-flight input retains it and sends a keepalive with the in-flight id", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    due(w, "A");
    type(w, "A", "venue", "3층 회의실[A]", { caret: 9 });
    assert.ok(w.leave(a));
    assert.deepEqual(a.retained.at(-1), { kind: "leave", changes: { title: "주간 회의[A]", venue: "3층 회의실[A]" } });
    const keep = a.http.find((r) => r.kind === "keepalive")!.body!.info_cas;
    assert.equal(keep.title!.write, "A1-1", "the in-flight write keeps its id");
    assert.equal(keep.venue!.write, "A1-2");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의[A]");
    assert.equal(w.srv.units.venue, "3층 회의실[A]");
  });
  it("C7: an old tab's tokenless save is taken like an outside change", () => {
    const w = world();
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    w.srv.outside("venue", "옛 탭 장소");
    w.srv.outside("title", "옛 탭 제목");
    save(w, "A");
    w.settle();
    assert.equal(w.srv.units.venue, "옛 탭 장소");
    assert.equal(scr(w, "A").venue, "옛 탭 장소");
    assert.equal(w.srv.units.title, "옛 탭 제목");
    assert.equal(retainedText(w, "A"), "주간 회의[A]");
  });
});

describe("D: server-side changes", () => {
  it("D1: an AI correction to the field being typed in merges into the screen", () => {
    const w = world();
    type(w, "A", "agenda", "예산 검토와 일정", { caret: 8 });
    w.srv.outside("agenda", "[AI]예산 검토");
    w.settle();
    assert.equal(scr(w, "A").agenda, "[AI]예산 검토와 일정");
    assert.equal(w.srv.units.agenda, "[AI]예산 검토와 일정");
  });
  it("D5: a cleared title comes back as the minutes title on blur, without a save loop", () => {
    const w = world({}, ["A", "B"], { minutesTitle: MINUTES_TITLE });
    const a = w.screen("A");
    type(w, "A", "title", "", { selection: [0, 5], caret: 0 });
    save(w, "A");
    assert.equal(w.srv.units.title, MINUTES_TITLE);
    assert.equal(scr(w, "A").title, "", "kept while typing (rule 6)");
    assert.equal(stepInfo(a.sync!, { t: "due" }).send, null, "the accepted value is not unsaved");
    w.step(a, { t: "blur" });
    assert.equal(scr(w, "A").title, MINUTES_TITLE);
    w.settle();
    assert.equal(a.http.length, 0);
  });
  it("D5: participant lines the server cleans are shown after leaving the field", () => {
    const w = world({}, ["A", "B"], { participantLines: true });
    type(w, "A", "participantsText", "Example Org: Kim\n\n  Example Org: Lee", { caret: 37 });
    save(w, "A");
    assert.equal((w.srv.units.participants as { text: string }).text, "Example Org: Kim\nExample Org: Lee");
    type(w, "A", "venue", "4층", { selection: [0, 6], caret: 2 });
    assert.equal(scr(w, "A").participantsText, "Example Org: Kim\nExample Org: Lee", "moving to another text field applies it");
  });
  it("D6: an invalid value stays on screen and is resent only after the next input", () => {
    const w = world();
    const a = w.screen("A");
    const long = "가".repeat(201);
    type(w, "A", "title", long, { selection: [0, 5], caret: 201 });
    save(w, "A");
    assert.deepEqual(a.refused, [{ unit: "title", reason: "invalid" }]);
    assert.equal(stepInfo(a.sync!, { t: "due" }).send, null);
    type(w, "A", "title", "가".repeat(200), { caret: 200 });
    save(w, "A");
    assert.equal(w.srv.units.title, "가".repeat(200));
  });
});

describe("a refused project change", () => {
  it("is reported as forbidden, not as a malformed value", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "title", "Demo", { caret: 4 });
    const sent = stepInfo(a.sync!, { t: "due" }).send;
    const entry = sent!.info_cas.title!;
    const fx = stepInfo(a.sync!, { t: "written", body: sent!, rev: "r2", revBefore: "r1",
      results: { title: { status: "invalid", reason: "forbidden", value: entry.value, token: entry.base } } });
    assert.deepEqual(fx.refused, [{ unit: "title", reason: "forbidden" }]);
  });
});

describe("screen rules", () => {
  it("rule 2: a read while the field is sending is not applied, and a read follows the result", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    due(w, "A");
    w.srv.outside("title", "[AI]주간 회의");
    w.step(a, { t: "hello" });
    land(w, "A", "read");
    reply(w, "A", "read");
    assert.equal(scr(w, "A").title, "주간 회의[A]");
    assert.ok(a.sync!.readAfterSend);
    land(w, "A");
    reply(w, "A");
    assert.equal(scr(w, "A").title, "[AI]주간 회의[A]");
  });
  it("rule 3: a read started before a save result is not applied to that unit and reruns", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "title", "주간 회의[A]", { caret: 8 });
    due(w, "A");
    land(w, "A");
    w.step(a, { t: "hello" });
    reply(w, "A");
    type(w, "A", "title", "주간 회의", { selection: [5, 8], caret: 5 });
    land(w, "A", "read");
    reply(w, "A", "read");
    assert.equal(scr(w, "A").title, "주간 회의", "the stale read did not bring back the deleted text");
    assert.equal(a.http.filter((r) => r.kind === "read").length, 1, "one rerun");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의");
  });
  it("rule 3: reads are single flight with one rerun, and a known info_rev is skipped", () => {
    const w = world();
    const a = w.screen("A"), sync = a.sync!;
    assert.equal(stepInfo(sync, { t: "signal", rev: sync.rev }).read, null);
    const first = stepInfo(sync, { t: "signal", rev: "other" }).read;
    assert.ok(first);
    assert.equal(stepInfo(sync, { t: "hello" }).read, null);
    assert.equal(stepInfo(sync, { t: "signal", rev: "again" }).read, null);
    const info = w.srv.read();
    const rerun = stepInfo(sync, { t: "read", ticket: first, info: info.info, rev: info.info_rev }).read;
    assert.ok(rerun, "one rerun after the queued signals");
    assert.equal(stepInfo(sync, { t: "read", ticket: rerun, info: info.info, rev: info.info_rev }).read, null);
    assert.equal(sync.rev, w.srv.rev());
  });
  it("my own save's echo is known from the save response and is not read", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "venue", "3층 회의실 옆", { caret: 9 });
    due(w, "A");
    land(w, "A");
    assert.equal(w.deliver(a), true, "the echo arrives before the response");
    assert.equal(a.http.some((r) => r.kind === "read"), false, "a signal during the save waits for its result");
    reply(w, "A");
    assert.equal(a.http.length, 0, "no read after the response");
    assert.equal(a.sync!.rev, w.srv.rev());
    assert.deepEqual(a.inbox, []);
  });
  it("a save applied on a rev the screen did not know is followed by a read", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "venue", "3층 회의실 옆", { caret: 9 });
    due(w, "A");
    w.srv.outside("agenda", "AI가 고친 안건");
    land(w, "A");
    reply(w, "A");
    assert.notEqual(a.sync!.rev, w.srv.rev(), "the response rev is not taken over an unseen change");
    w.settle();
    assert.equal(scr(w, "A").agenda, "AI가 고친 안건");
    assert.equal(a.sync!.rev, w.srv.rev());
  });
  it("a signal for someone else's change during my save is read after the result", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "venue", "3층 회의실 옆", { caret: 9 });
    due(w, "A");
    land(w, "A");
    const mine = w.srv.rev();
    w.srv.outside("agenda", "AI가 고친 안건");
    w.deliver(a);
    w.deliver(a);
    assert.equal(a.http.some((r) => r.kind === "read" && !r.arrived), false);
    reply(w, "A");
    assert.equal(a.sync!.rev, mine, "rev before matched, so the response rev is known");
    assert.ok(a.http.some((r) => r.kind === "read"), "the later signal still reads");
    w.settle();
    assert.equal(scr(w, "A").agenda, "AI가 고친 안건");
  });
  it("rule 1: one save in flight per unit, and typing during it is sent after the result", () => {
    const w = world();
    const a = w.screen("A");
    type(w, "A", "title", "주간 회의 1", { caret: 7 });
    due(w, "A");
    type(w, "A", "title", "주간 회의 12", { caret: 8 });
    assert.equal(stepInfo(a.sync!, { t: "due" }).send, null);
    land(w, "A");
    reply(w, "A");
    w.settle();
    assert.equal(w.srv.units.title, "주간 회의 12");
  });
  it("the saved value of each unit is sent as the server shape", () => {
    const w = world();
    type(w, "A", "participantsText", " Example Org: Kim, Lee ", { caret: 22 });
    type(w, "A", "projectValue", "p2");
    const send = stepInfo(w.screen("A").sync!, { t: "due" }).send!;
    const units = Object.keys(send.info_cas) as InfoUnit[];
    assert.deepEqual(units.sort(), ["participants", "project"]);
    assert.deepEqual(send.info_cas.participants!.value, { text: "Example Org: Kim, Lee", status: "" });
    assert.deepEqual(send.info_cas.project!.value, { project: "사업 둘", project_source: "fixed", project_id: "p2" });
    assert.equal(send.session_id, "sid-demo");
  });
});
