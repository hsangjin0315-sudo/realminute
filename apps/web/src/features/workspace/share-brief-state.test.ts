import assert from "node:assert/strict";
import { test } from "node:test";
import {
  BriefRequestTracker,
  canShareBrief,
  parseShareBriefPayload,
  settleShareBriefState,
  shareBriefSourceLabel,
  shareBriefStatusMessage,
  type ShareBriefStateHandlers,
} from "./share-brief.ts";

test("canShareBrief: ready 상태의 비어 있지 않은 요약만 공유 허용", () => {
  assert.equal(canShareBrief(null), false);
  assert.equal(canShareBrief({ status: "missing", source: "none", stale: false, brief: "", html: "", sourceSha256: "abc" }), false);
  assert.equal(canShareBrief({ status: "stale", source: "ai", stale: true, brief: "old", html: "", sourceSha256: "abc" }), false);
  assert.equal(canShareBrief({ status: "ready", source: "ai", stale: false, brief: "   ", html: "", sourceSha256: "abc" }), false);
  assert.equal(canShareBrief({ status: "ready", source: "ai", stale: false, brief: "[확정]\n- 배포 확정", html: "", sourceSha256: "abc" }), true);
  assert.equal(canShareBrief({ status: "ready", source: "manual", stale: false, brief: "[보류]\n- 도구 도입", html: "", sourceSha256: "abc" }), true);
});

test("parseShareBriefPayload: stale 응답은 brief와 html을 비워 공유를 차단한다", () => {
  const stale = parseShareBriefPayload({
    status: "stale",
    source: "ai",
    stale: true,
    brief: "낡은 요약",
    brief_html: "<p>낡은 요약</p>",
    source_sha256: "v2hash",
  });
  assert.equal(stale.status, "stale");
  assert.equal(stale.stale, true);
  assert.equal(stale.brief, "");
  assert.equal(stale.html, "");
  assert.equal(canShareBrief(stale), false);
  assert.match(shareBriefStatusMessage(stale), /수정/);
});

test("settleShareBriefState: missing/stale에서는 직접 입력을 열고, 늦은 응답은 버린다", () => {
  const tracker = new BriefRequestTracker();
  const events: string[] = [];
  const handlers: ShareBriefStateHandlers = {
    setState: (st) => { events.push(`state:${st.status}:${st.source}`); },
    setDraft: (d) => { events.push(`draft:${d}`); },
    setEditing: (e) => { events.push(`editing:${e}`); },
    setMessage: (m) => { events.push(`msg:${m ? "set" : "empty"}`); },
    setConflict: (c) => { events.push(`conflict:${c}`); },
    setBusy: (b) => { events.push(`busy:${b}`); },
  };

  const oldReq = tracker.next();
  const newReq = tracker.next();
  settleShareBriefState(tracker, oldReq, {
    ok: true,
    state: parseShareBriefPayload({ status: "ready", source: "ai", stale: false, brief: "v1 brief", source_sha256: "h1" }),
  }, handlers);
  assert.deepEqual(events, []);

  settleShareBriefState(tracker, newReq, {
    ok: true,
    state: parseShareBriefPayload({ status: "missing", source: "none", stale: false, brief: "", source_sha256: "h2" }),
  }, handlers);
  assert.deepEqual(events, ["state:missing:none", "conflict:false", "draft:", "editing:true", "msg:set", "busy:false"]);
  assert.equal(shareBriefSourceLabel("ai"), "AI 작성");
  assert.equal(shareBriefSourceLabel("manual"), "직접 입력");
  assert.equal(shareBriefSourceLabel("none"), "");
});

test("settleShareBriefState: 계정 전환으로 추적기가 갱신되면 늦은 저장 응답과 오류도 무시한다", () => {
  const tracker = new BriefRequestTracker();
  const events: string[] = [];
  const handlers: ShareBriefStateHandlers = {
    setState: (st) => { events.push(`state:${st.status}`); },
    setDraft: (d) => { events.push(`draft:${d}`); },
    setEditing: (e) => { events.push(`editing:${e}`); },
    setMessage: (m) => { events.push(`msg:${m}`); },
    setConflict: (c) => { events.push(`conflict:${c}`); },
    setBusy: (b) => { events.push(`busy:${b}`); },
  };
  const saveBeforeSwitch = tracker.next();
  tracker.next();
  settleShareBriefState(tracker, saveBeforeSwitch, {
    ok: true,
    state: parseShareBriefPayload({ status: "ready", source: "manual", stale: false, brief: "old account brief", source_sha256: "h1" }),
  }, handlers);
  settleShareBriefState(tracker, saveBeforeSwitch, {
    ok: false,
    error: "late failure",
  }, handlers);
  assert.deepEqual(events, []);
});

function recorder() {
  const events: string[] = [];
  const handlers: ShareBriefStateHandlers = {
    setState: (st) => { events.push(`state:${st.sourceSha256}:${st.html}`); },
    setDraft: (d) => { events.push(`draft:${d}`); },
    setEditing: (e) => { events.push(`editing:${e}`); },
    setMessage: (m) => { events.push(`msg:${m}`); },
    setConflict: (c) => { events.push(`conflict:${c}`); },
    setBusy: (b) => { events.push(`busy:${b}`); },
  };
  return { events, handlers };
}

const ready = parseShareBriefPayload({ status: "ready", source: "ai", stale: false, brief: "brief", brief_html: "<p>brief</p>", source_sha256: "h2" });

test("settleShareBriefState: 최신 ready 응답은 HTML을 넘기고 편집을 닫고 메시지를 비운다", () => {
  const tracker = new BriefRequestTracker();
  const { events, handlers } = recorder();
  settleShareBriefState(tracker, tracker.next(), { ok: true, state: ready }, handlers);
  assert.deepEqual(events, ["state:h2:<p>brief</p>", "conflict:false", "draft:brief", "editing:false", "msg:", "busy:false"]);
});

test("settleShareBriefState: 최신 요청 실패는 사유를 보이고 진행 상태를 푼다", () => {
  const tracker = new BriefRequestTracker();
  const { events, handlers } = recorder();
  settleShareBriefState(tracker, tracker.next(), { ok: false, error: "실패" }, handlers);
  assert.deepEqual(events, ["conflict:false", "msg:실패", "busy:false"]);
});

test("settleShareBriefState: 저장 충돌 뒤 다시 불러오면 기준 해시만 새로 받고 초안은 남긴다", () => {
  const tracker = new BriefRequestTracker();
  const { events, handlers } = recorder();
  settleShareBriefState(tracker, tracker.next(), { ok: false, error: "충돌", conflict: true }, handlers);
  assert.deepEqual(events, ["conflict:true", "msg:충돌", "busy:false"]);
  events.length = 0;
  settleShareBriefState(tracker, tracker.next(), { ok: true, state: ready, keepDraft: true }, handlers);
  assert.equal(events.some((event) => event.startsWith("draft:")), false);
  assert.deepEqual(events.slice(0, 3), ["state:h2:<p>brief</p>", "conflict:false", "editing:true"]);
});
