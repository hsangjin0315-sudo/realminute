// 노트에 빈 값으로 분명하면 비운 대로 복사하고, 노트값을 못 받아 온 때만 회의 줄로 되돌린다.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { recSetupStore, repeatFormFromPast, type RepeatSeed } from "./rec-setup.ts";
import { repeatPastIntoNew } from "./flow.ts";
import { flowStore } from "./flow-store.ts";
import { readLocalNote } from "../note/local-note.ts";
import { reg } from "../../registry.ts";
import { optionsStore } from "../note/options.ts";
import type { Session } from "../../types.ts";

function stubStorage() {
  const saved = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value); },
      removeItem: (key: string) => { values.delete(key); },
    },
  });
  return () => {
    if (saved) Object.defineProperty(globalThis, "localStorage", saved);
    else Reflect.deleteProperty(globalThis, "localStorage");
  };
}

const session = (over: Partial<Session> = {}): Session => ({
  session_id: "s1",
  project: "메콩 수자원",
  project_id: "p1",
  project_source: "fixed",
  venue: "마곡",
  speech_language: "ko-uz",
  audience: "domestic",
  ...over,
});

const note = (over: Partial<RepeatSeed> = {}): RepeatSeed => ({
  title: "", projectValue: "", projectEtc: "", venue: "", agenda: "", meetingPurpose: "auto", participantsText: "", participantsStatus: "", ...over,
});

describe("repeatFormFromPast", () => {
  it("노트의 빈 사업값은 비운 대로 복사하고 회의 줄로 되살리지 않는다", () => {
    const form = repeatFormFromPast(
      session(),
      note(),
      true,
    );
    assert.equal(form.projectValue, "");
    assert.equal(form.projectEtc, "");
    assert.equal(form.venue, "");
    assert.equal(form.participantsText, "");
    // 회의 줄이 아닌 노트 바깥 값(대화 언어·공유 대상)은 회의 줄에서 가져온다.
    assert.equal(form.speechLanguage, "ko-uz");
    assert.equal(form.audience, "domestic");
  });

  it("노트값을 못 받아 온 때만 회의 줄로 되돌린다", () => {
    optionsStore.set({ projectOptions: [{ id: "p1", label: "메콩 수자원" }] });
    const form = repeatFormFromPast(session(), undefined, false);
    assert.equal(form.projectValue, "p1");
    assert.equal(form.projectEtc, "");
    assert.equal(form.venue, "마곡");
    assert.equal(form.participantsText, "");
  });

  it("기타 직접 입력 사업값과 빈 문자열이 아닌 값을 그대로 둔다", () => {
    const form = repeatFormFromPast(
      session({ project: "옛날 줄", project_id: "", project_source: "" }),
      note({ projectValue: "__etc__", projectEtc: "직접 입력 사업", venue: "판교", participantsText: "A: 김" }),
      true,
    );
    assert.equal(form.projectValue, "__etc__");
    assert.equal(form.projectEtc, "직접 입력 사업");
    assert.equal(form.venue, "판교");
    assert.equal(form.participantsText, "A: 김");
  });

  it("제목과 안건·회의 성격을 노트에서 복사한다", () => {
    const form = repeatFormFromPast(
      session({ title: "옛 제목", agenda: "옛 안건", meeting_purpose: "cooperation" }),
      note({ title: "데모 정례회의", agenda: "진행 상황", meetingPurpose: "progress" }),
      true,
    );
    assert.equal(form.title, "데모 정례회의");
    assert.equal(form.agenda, "진행 상황");
    assert.equal(form.meetingPurpose, "progress");
  });

  it("AI가 지은 제목도 화면에 보이는 대로 복사한다", () => {
    const form = repeatFormFromPast(session({ title: "데모 예산 점검" }), note({ title: "데모 예산 점검" }), true);
    assert.equal(form.title, "데모 예산 점검");
  });

  it("노트값을 못 받아 온 때는 회의 줄의 제목·안건·회의 성격을 쓴다", () => {
    const form = repeatFormFromPast(
      session({ title: "데모 정례회의", agenda: "진행 상황", meeting_purpose: "progress" }),
      undefined,
      false,
    );
    assert.equal(form.title, "데모 정례회의");
    assert.equal(form.agenda, "진행 상황");
    assert.equal(form.meetingPurpose, "progress");
  });

  it("복사한 참석자는 예정으로 표시하고 명단이 없으면 표시하지 않는다", () => {
    assert.equal(repeatFormFromPast(session(), note({ participantsText: "A: 김" }), true).participantsStatus, "planned");
    assert.equal(repeatFormFromPast(session(), note(), true).participantsStatus, "");
  });

  it("대화 언어·공유 대상이 비어 있거나 알 수 없으면 기본값으로 둔다", () => {
    const form = repeatFormFromPast(session({ speech_language: "xx-??", audience: "unknown" }), undefined, false);
    assert.equal(form.speechLanguage, "ko");
    assert.equal(form.audience, "internal");
  });
});

describe("repeatPastIntoNew", () => {
  it("제목과 회의 정보를 새 회의 노트에 넣는다", async () => {
    const restore = stubStorage();
    const savedFetch = globalThis.fetch;
    const savedReg = { ...reg };
    const opened: string[] = [];
    try {
      globalThis.fetch = (async () => { throw new TypeError("offline"); }) as typeof fetch;
      reg.past = { ...reg.past, refreshSessions: async () => {}, openLocal: async () => { opened.push("local"); }, openDetail: async (sid: string) => { opened.push(sid); } } as typeof reg.past;
      optionsStore.set({ projectOptions: [{ id: "p1", label: "메콩 수자원" }] });
      recSetupStore.set({ speechLanguage: "ko", audience: "internal", language: "ko", extraPaths: "" });
      flowStore.set({ isRecording: false, preparedSid: null });
      repeatPastIntoNew(
        session(),
        note({ title: "데모 정례회의", venue: "마곡", agenda: "진행 상황", meetingPurpose: "progress", participantsText: "B: 이" }),
        true,
      );
      for (let i = 0; i < 50 && !opened.length; i++) await new Promise((r) => setTimeout(r, 5));
      const saved = readLocalNote();
      assert.ok(saved, "새 회의 노트가 이 기기에 만들어진다");
      assert.equal(saved.info.title, "데모 정례회의");
      assert.equal(saved.info.venue, "마곡");
      assert.equal(saved.info.agenda, "진행 상황");
      assert.equal(saved.info.meetingPurpose, "progress");
      assert.equal(saved.info.participantsText, "B: 이");
      assert.equal(saved.info.projectValue, "");
      assert.equal(recSetupStore.get().speechLanguage, "ko-uz");
      assert.equal(recSetupStore.get().audience, "domestic");
    } finally {
      globalThis.fetch = savedFetch;
      Object.assign(reg, savedReg);
      restore();
    }
  });

  it("녹음 중에는 아무것도 바꾸지 않는다", () => {
    const restore = stubStorage();
    try {
      recSetupStore.set({ speechLanguage: "ko", audience: "internal" });
      flowStore.set({ isRecording: true });
      repeatPastIntoNew(session(), note({ venue: "마곡" }), true);
      assert.equal(recSetupStore.get().speechLanguage, "ko");
      assert.equal(recSetupStore.get().audience, "internal");
    } finally {
      flowStore.set({ isRecording: false });
      restore();
    }
  });
});
