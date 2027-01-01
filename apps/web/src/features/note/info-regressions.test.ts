import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { openInfoSync, rememberCarried, stepInfo, unsavedInfo, type InfoField, type InfoRead, type InfoSync, type ProjectWire } from "./info-sync.ts";
import { PROJECT_ETC, createWorld, testCodec, type InfoValues, type World } from "./info-sync-fake.ts";
import { projectCodec } from "./note-store.ts";

const BASE: InfoValues = {
  title: "주간 회의", venue: "3층 회의실", agenda: "예산 검토", meeting_purpose: "auto", author_model: "spark",
  participants: { text: "Example Org: Kim", status: "" },
  project: { project: "사업A", project_source: "etc", project_id: "" },
};

function world(init: Partial<InfoValues> = {}, up: Record<string, boolean> = {}): World {
  const w = createWorld({ ...BASE, ...init }, ["A", "B"]);
  for (const s of w.screens) { w.open(s, up[s.id] ?? true); w.arrive(s); w.answer(s); }
  return w;
}
const scr = (w: World, id: string) => w.screen(id).sync!.screen;
const type = (w: World, id: string, field: InfoField, value: string, caret?: number) =>
  w.step(w.screen(id), { t: "input", field, value, caret });
const pending = (w: World, id: string, kind: string, arrived: boolean) => {
  const i = w.screen(id).http.filter((r) => r.arrived === arrived).findIndex((r) => r.kind === kind);
  assert.ok(i >= 0, `${id} has a ${arrived ? "answered" : "pending"} ${kind}`);
  return i;
};
const due = (w: World, id: string) => w.step(w.screen(id), { t: "due" });
const land = (w: World, id: string, kind = "write") => w.arrive(w.screen(id), pending(w, id, kind, false));
const reply = (w: World, id: string, kind = "write") => w.answer(w.screen(id), pending(w, id, kind, true));
const save = (w: World, id: string) => { due(w, id); land(w, id); reply(w, id); };
const count = (text: string, part: string) => text.split(part).length - 1;
const retained = (w: World, id: string) => w.screen(id).retained.map((r) => Object.values(r.changes).join("|")).join("||");

describe("fixed regressions from the memo-room info path", () => {
  it("1170 item 1: a screen holding an older read cannot revert a peer's saved venue", () => {
    const w = world({}, { B: false });
    type(w, "A", "venue", "별관 2층", 5);
    save(w, "A");
    type(w, "B", "title", "주간 회의 B", 7);
    save(w, "B");
    assert.equal(w.srv.units.venue, "별관 2층", "B's save carried only the unit B changed");
    w.hello(w.screen("B"));
    w.settle();
    assert.equal(w.srv.units.venue, "별관 2층");
    assert.equal(scr(w, "B").venue, "별관 2층");
    assert.equal(w.srv.units.title, "주간 회의 B");
  });

  it("1170 item 1: the older screen typing in the same field merges instead of reverting", () => {
    const w = world({}, { B: false });
    type(w, "A", "venue", "3층 회의실 [A]", 9);
    save(w, "A");
    type(w, "B", "venue", "[B]3층 회의실", 3);
    save(w, "B");
    w.hello(w.screen("B"));
    w.settle();
    assert.equal(w.srv.units.venue, "[B]3층 회의실 [A]");
    assert.equal(scr(w, "A").venue, "[B]3층 회의실 [A]");
  });

  it("1170 item 2: input typed while the socket is down survives the reconnect and is saved (was: epoch change rollback)", () => {
    const w = world({}, { B: false });
    type(w, "B", "agenda", "예산 검토 [B]", 9);
    w.hello(w.screen("B"));
    assert.equal(scr(w, "B").agenda, "예산 검토 [B]", "the reconnect read does not roll the input back");
    w.settle();
    assert.equal(w.srv.units.agenda, "예산 검토 [B]");
    assert.equal(scr(w, "A").agenda, "예산 검토 [B]");
  });

  it("1172: two screens opened from different reads keep both inputs (was: losing seed in an empty room)", () => {
    const w = createWorld(BASE, ["A", "B"]);
    const [a, b] = w.screens;
    w.open(a); w.arrive(a); w.answer(a);
    w.srv.outside("venue", "3층 회의실 (변경)");
    w.open(b); w.arrive(b); w.answer(b);
    type(w, "A", "venue", "[A]3층 회의실", 3);
    type(w, "B", "venue", "3층 회의실 (변경) [B]", 15);
    save(w, "B");
    save(w, "A");
    w.settle();
    const kept = w.srv.units.venue as string;
    assert.ok(kept.includes("[B]"));
    assert.ok(kept.includes("[A]") || retained(w, "A").includes("[A]"), "A's input is saved or offered back, never silently dropped");
    assert.equal(scr(w, "A").venue, kept);
  });

  it("1173: the first info typed into a meeting reaches the server", () => {
    const empty: InfoValues = { ...BASE, title: "", venue: "", agenda: "", participants: { text: "", status: "" }, project: { project: "", project_source: "", project_id: "" } };
    const w = world(empty);
    type(w, "A", "title", "첫 제목", 4);
    save(w, "A");
    assert.equal(w.srv.units.title, "첫 제목");
    const late = createWorld(w.srv.units, ["C"]);
    const c = late.screens[0];
    late.open(c); late.arrive(c); late.answer(c);
    assert.equal(c.sync!.screen.title, "첫 제목");
  });

  it("1182 item 1: my save before the socket is up cannot revert a peer's later saved venue", () => {
    const w = world({}, { B: false });
    type(w, "B", "title", "주간 회의 (B)", 9);
    save(w, "B");
    type(w, "A", "venue", "별관 2층", 5);
    save(w, "A");
    w.hello(w.screen("B"));
    w.settle();
    assert.equal(w.srv.units.venue, "별관 2층");
    assert.equal(scr(w, "B").venue, "별관 2층");
    assert.equal(w.srv.units.title, "주간 회의 (B)");
  });

  it("1182 item 2: my typing and a peer's next edit never double the text", () => {
    const w = world();
    type(w, "A", "agenda", "예산 검토 [A]", 9);
    type(w, "B", "agenda", "[B]예산 검토", 3);
    save(w, "B");
    save(w, "A");
    w.settle();
    const agenda = w.srv.units.agenda as string;
    assert.equal(count(agenda, "[A]"), 1);
    assert.equal(count(agenda, "[B]"), 1);
    assert.equal(count(agenda, "예산 검토"), 1);
    assert.equal(scr(w, "A").agenda, agenda);
    assert.equal(scr(w, "B").agenda, agenda);
  });

  it("1182 item 3: a save in flight while a peer saves, then more typing, never doubles the text", () => {
    const w = world();
    type(w, "A", "venue", "3층 회의실 [A1]", 10);
    due(w, "A");
    type(w, "B", "venue", "[B]3층 회의실", 3);
    save(w, "B");
    land(w, "A");
    type(w, "A", "venue", "3층 회의실 [A1][A2]", 14);
    reply(w, "A");
    w.settle();
    const venue = w.srv.units.venue as string;
    for (const part of ["[A1]", "[A2]", "[B]", "3층 회의실"]) assert.equal(count(venue, part), 1, `${part} once in ${venue}`);
    assert.equal(scr(w, "A").venue, venue);
    assert.equal(scr(w, "B").venue, venue);
  });
});

describe("project unit: a teammate's later pick", () => {
  it("my unsaved etc text is retained when a teammate picks a fixed project first", () => {
    const w = world();
    type(w, "A", "projectEtc", "사업A 2단계", 7);
    type(w, "B", "projectValue", "p1");
    save(w, "B");
    save(w, "A");
    w.settle();
    assert.deepEqual(w.srv.units.project, { project: "사업 하나", project_source: "fixed", project_id: "p1" });
    assert.ok(retained(w, "A").includes("사업A 2단계"), "my text is offered back, not silently dropped");
    assert.equal(scr(w, "A").projectValue, "p1");
  });

  it("my in-flight etc text is retained when the teammate's pick lands before it", () => {
    const w = world();
    type(w, "A", "projectEtc", "사업A 2단계", 7);
    due(w, "A");
    type(w, "B", "projectValue", "p1");
    save(w, "B");
    land(w, "A");
    reply(w, "A");
    w.settle();
    assert.equal((w.srv.units.project as { project_id: string }).project_id, "p1");
    assert.ok(retained(w, "A").includes("사업A 2단계"));
  });

  it("a teammate's later pick replaces my already saved etc text (accepted)", () => {
    const w = world();
    type(w, "A", "projectEtc", "사업A 2단계", 7);
    save(w, "A");
    type(w, "B", "projectValue", "p1");
    save(w, "B");
    w.settle();
    assert.equal((w.srv.units.project as { project_id: string }).project_id, "p1");
    assert.equal(retained(w, "A"), "");
    assert.equal(scr(w, "A").projectValue, "p1");
    assert.notEqual(scr(w, "B").projectValue, PROJECT_ETC);
  });
});

describe("project unit: 기타 text equal to a listed project's label", () => {
  const read = (project: ProjectWire, token: string): InfoRead => ({
    title: { value: "", token: "t" }, venue: { value: "", token: "v" }, agenda: { value: "", token: "a" },
    meeting_purpose: { value: "auto", token: "m" }, author_model: { value: "spark", token: "s" },
    participants: { value: { text: "", status: "" }, token: "p" }, project: { value: project, token },
  });
  const codec = projectCodec(() => [{ id: "p1", label: "Example Alpha" }]);
  const none = { project: "", project_source: "", project_id: "" };

  it("saves once: the server's echo of what I sent is not new input", () => {
    const s = openInfoSync({ sid: "example", prefix: "x", codec, info: read(none, "j0"), rev: "r0" });
    stepInfo(s, { t: "input", field: "projectValue", value: PROJECT_ETC });
    stepInfo(s, { t: "input", field: "projectEtc", value: "Example Alpha", caret: 13 });
    const fx = stepInfo(s, { t: "blur" });
    const sent = fx.send!.info_cas.project!;
    assert.deepEqual(sent.value, { project: "Example Alpha", project_source: "etc", project_id: "" });
    const after = stepInfo(s, { t: "written", body: fx.send!, results: { project: { status: "ok", value: sent.value, token: "j1" } }, rev: "r1", revBefore: "r0" });
    assert.equal(after.idle, null, "no save is scheduled");
    assert.equal(stepInfo(s, { t: "due" }).send, null);
    assert.deepEqual(unsavedInfo(s), {});
  });

  it("a teammate's later 기타 text replaces mine instead of being glued to it", () => {
    const s = openInfoSync({ sid: "example", prefix: "x", codec, info: read(none, "j0"), rev: "r0" });
    stepInfo(s, { t: "input", field: "projectValue", value: PROJECT_ETC });
    stepInfo(s, { t: "input", field: "projectEtc", value: "Example Alpha", caret: 13 });
    const fx = stepInfo(s, { t: "blur" });
    stepInfo(s, { t: "written", body: fx.send!, results: { project: { status: "ok", value: fx.send!.info_cas.project!.value, token: "j1" } }, rev: "r1", revBefore: "r0" });
    const r = stepInfo(s, { t: "signal", rev: "r2" }).read!;
    stepInfo(s, { t: "read", ticket: r, info: read({ project: "Example Beta", project_source: "etc", project_id: "" }, "j2"), rev: "r2" });
    assert.equal(s.screen.projectEtc, "Example Beta");
    assert.equal(stepInfo(s, { t: "due" }).send, null);
  });
});

describe("two-screen measurement, 2026-11-11", () => {
  it("a peer's insert whose position the comparison cannot pin next to my insert is not interleaved into it", () => {
    const w = world({ venue: "[b100]" });
    const drain = (id: string) => { const s = w.screen(id); while (w.deliver(s) || w.arrive(s) || w.answer(s)) {} };
    type(w, "A", "venue", "[b100][a08", 10);
    type(w, "B", "venue", "[b100][", 7);
    due(w, "B");
    drain("B");
    drain("A");
    assert.equal(scr(w, "A").venue, "[b100][a08[", "B's bracket lands after A's insert at the same place");
    type(w, "A", "venue", "[b100][a089] 층[", 15);
    type(w, "B", "venue", "[b100][b101] 층", 14);
    due(w, "A");
    drain("A");
    due(w, "B");
    drain("B");
    w.settle();
    const final = w.srv.units.venue as string;
    assert.ok(final.includes("[a089] 층"), `A's text stays in one piece: ${final}`);
    assert.ok(final.includes("[b101] 층") || retained(w, "B").includes("[b101] 층"), `B's text is saved whole or retained whole: ${final} / ${retained(w, "B")}`);
    assert.equal(scr(w, "B").venue, final);
  });
});

describe("Korean composition whose compositionend never arrives", () => {
  it("leaving the field ends the composition and saves it", () => {
    const w = world();
    const a = w.screen("A");
    w.step(a, { t: "compose", field: "venue", on: true });
    type(w, "A", "venue", "3층 회의실 별관", 10);
    const fx = w.step(a, { t: "blur" });
    assert.equal(a.sync!.composing, null);
    assert.equal(fx.send?.info_cas.venue?.value, "3층 회의실 별관");
  });
});

describe("a title the stop carried outside info_cas", () => {
  const read = (title: string, token: string): InfoRead => ({
    title: { value: title, token }, venue: { value: "", token: "v" }, agenda: { value: "", token: "a" },
    meeting_purpose: { value: "auto", token: "m" }, author_model: { value: "spark", token: "s" },
    participants: { value: { text: "", status: "" }, token: "p" },
    project: { value: { project: "", project_source: "", project_id: "" }, token: "j" },
  });
  const arrive = (s: InfoSync, title: string, token: string) => {
    const ticket = stepInfo(s, { t: "signal", rev: token }).read!;
    return stepInfo(s, { t: "read", ticket, info: read(title, token), rev: token });
  };

  it("is taken as mine only once: a teammate's later return to the same title is not answered with my old screen", () => {
    const s = openInfoSync({ sid: "example", prefix: "x", codec: testCodec, info: read("주간", "t0"), rev: "t0" });
    stepInfo(s, { t: "input", field: "title", value: "주간 회의", caret: 5 });
    rememberCarried(s);
    arrive(s, "주간 회의", "t1");
    assert.equal(s.screen.title, "주간 회의");
    arrive(s, "주간 회의 X", "t2");
    assert.equal(s.screen.title, "주간 회의 X");
    arrive(s, "주간 회의", "t3");
    assert.equal(s.screen.title, "주간 회의", "the teammate's undo shows");
    assert.equal(stepInfo(s, { t: "due" }).send, null, "nothing is sent without typing");
  });
});
