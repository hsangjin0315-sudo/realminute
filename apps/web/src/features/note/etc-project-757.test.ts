import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { infoOf, noteBody, PROJECT_ETC, type NoteInfo } from "./note-store.ts";
import { repeatFormFromPast } from "../new/rec-setup.ts";
import { buildInfoPayload, savedInfoDraft, type InfoDraft } from "../workspace/info-adapter.ts";
import { pastStore, refreshFacets } from "../past/past-store.ts";
import type { Session } from "../../types.ts";

const session = (over: Partial<Session> = {}): Session => ({
  session_id: "s-etc",
  project: PROJECT_ETC,
  project_id: "",
  project_source: "etc",
  ...over,
});

const note = (over: Partial<NoteInfo> = {}): NoteInfo => ({
  title: "데모 회의", projectValue: PROJECT_ETC, projectEtc: "", venue: "",
  agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsStatus: "", participantsText: "",
  ...over,
});

const draft = (over: Partial<InfoDraft> = {}): InfoDraft => ({
  title: "데모 회의", date: "2026-09-30", timeStart: "14:00", timeEnd: "15:00",
  venue: "3층", participantsText: "가: 나", agenda: "",
  projectValue: PROJECT_ETC, projectEtc: "",
  ...over,
});

const options = [{ id: "p1", label: "데모 사업" }];

describe("etc project sentinel (#757)", () => {
  it("구분값 그대로 저장된 회의는 사업 없음으로 읽는다", () => {
    const info = infoOf(session(), "", []);
    assert.equal(info.projectValue, "");
    assert.equal(info.projectEtc, "");
  });

  it("직접 입력 칸이 비었거나 구분값 자체이면 사업을 저장하지 않는다", () => {
    const empty = noteBody(note(), []);
    assert.equal(empty.project, "");
    assert.equal(empty.project_source, "");
    const sentinel = noteBody(note({ projectEtc: PROJECT_ETC }), []);
    assert.equal(sentinel.project, "");
    assert.equal(sentinel.project_source, "");
  });

  it("같은 설정으로 새 회의를 열 때 구분값을 가져오지 않는다", () => {
    const form = repeatFormFromPast(session(), undefined, false);
    assert.equal(form.projectValue, "");
    assert.equal(form.projectEtc, "");
  });

  it("편집 복구와 저장 모양에도 구분값을 남기지 않는다", () => {
    const payload = { title: "Demo", meeting_date: "2026-10-01", meeting_time: "",
      venue: "", participants_text: "", agenda: "", project: PROJECT_ETC };
    const recovered = savedInfoDraft(payload);
    assert.equal(recovered?.projectValue, "");
    assert.equal(recovered?.projectEtc, "");
    assert.equal(buildInfoPayload(draft({ projectEtc: PROJECT_ETC }), options as never).project, "");
    assert.equal(buildInfoPayload(draft(), options as never).project, "");
  });

  it("사업 필터에 구분값을 올리지 않는다", async () => {
    const savedFetch = globalThis.fetch;
    const before = pastStore.get();
    try {
      globalThis.fetch = (async () => ({
        ok: true, status: 200,
        json: async () => ({ ok: true,
          projects: [
            { key: PROJECT_ETC, label: PROJECT_ETC, count: 2 },
            { key: "demo", label: "데모 사업", count: 1 },
          ],
          participants: [] }),
      })) as unknown as typeof fetch;
      await refreshFacets();
      const facets = pastStore.get().projectFacets;
      assert.ok(facets.every((p) => p.value !== PROJECT_ETC), "구분값 필터가 없어야 한다");
      assert.ok(facets.some((p) => p.value === "demo"), "진짜 사업 필터는 그대로 둔다");
    } finally {
      globalThis.fetch = savedFetch;
      pastStore.set({ projectFacets: before.projectFacets, participantFacets: before.participantFacets });
    }
  });
});
