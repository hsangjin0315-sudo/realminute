import { describe, it, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { ApiError } from "../../lib/api.ts";
import {
  accessStore,
  approvalStateMeta,
  cancelAccessModeRetry,
  changeMeetingGrant,
  createDialogBusyGate,
  currentUtcMonth,
  decideApproval,
  detectAccessFromLivePayload,
  detectAccessMode,
  formatAuditAction,
  formatAuditResult,
  formatPerson,
  formatTimestamp,
  grantKind,
  grantSubject,
  isApprovalChangedError,
  isApprovalRequiredError,
  isRecorderOfPreparedMeeting,
  isSelf,
  isValidMonth,
  loadAdminMeetings,
  loadApproval,
  loadAuditLog,
  loadMeetingAccess,
  managerId,
  resetAccessStoreForTest,
  roleChoicesFor,
  roleLabel,
  validateGrantRole,
} from "./access-store.ts";

describe("access-store helpers", () => {
  beforeEach(() => {
    resetAccessStoreForTest();
  });

  it("detects access control mode strictly from /api/meetings/live payload", () => {
    assert.equal(detectAccessFromLivePayload({ ok: true, screens: 1, editing: 0, presence: {} }), "off");
    assert.equal(detectAccessFromLivePayload({ ok: true, screens: 1, editing: 0 }), "on");
    assert.equal(detectAccessFromLivePayload({}), "unknown");
    assert.equal(detectAccessFromLivePayload({ ok: false }), "unknown");
    assert.equal(detectAccessFromLivePayload({ ok: true, views: 1 }), "unknown");
  });

  it("keeps mode off and skips access endpoint when presence is returned", async () => {
    const calls: string[] = [];
    await detectAccessMode(async <T>(url: string) => {
      calls.push(url);
      return { ok: true, screens: 1, editing: 0, presence: {} } as T;
    });
    assert.deepEqual(calls, ["/api/meetings/live"]);
    assert.equal(accessStore.get().mode, "off");
    assert.equal(accessStore.get().adminChecked, true);
    assert.equal(accessStore.get().isAdmin, false);
  });

  it("does not freeze mode off on transient /api/meetings/live failure or non-JSON 200", async () => {
    await detectAccessMode(async () => {
      throw new ApiError("bad gateway", 502, {});
    });
    assert.equal(accessStore.get().mode, "unknown");

    await detectAccessMode(async <T>() => ({}) as T);
    assert.equal(accessStore.get().mode, "unknown");

    await detectAccessMode(async <T>(url: string) => {
      if (url === "/api/meetings/live") return { ok: true, screens: 2, editing: 0 } as T;
      return { ok: true, me: "admin-id-001", meetings: [] } as T;
    });
    assert.equal(accessStore.get().mode, "on");
    assert.equal(accessStore.get().isAdmin, true);
    assert.equal(accessStore.get().me, "admin-id-001");
    assert.equal(accessStore.get().adminChecked, true);
  });

  it("retries admin check after transient failure and treats 400 or 403 as non-admin", async () => {
    await detectAccessMode(async <T>(url: string) => {
      if (url === "/api/meetings/live") return { ok: true, screens: 1, editing: 0 } as T;
      throw new ApiError("unavailable", 503, {});
    });
    assert.equal(accessStore.get().mode, "on");
    assert.equal(accessStore.get().adminChecked, false);

    await detectAccessMode(async (url: string) => {
      if (url === "/api/meetings/live") throw new Error("should not re-probe live");
      throw new ApiError("세션 식별자가 올바르지 않습니다.", 400, { ok: false });
    });
    assert.equal(accessStore.get().mode, "on");
    assert.equal(accessStore.get().adminChecked, true);
    assert.equal(accessStore.get().isAdmin, false);
  });

  it("keeps busy gate clearable across reload and invalidates on close", () => {
    const gate = createDialogBusyGate();
    const openSeq = gate.startOpen();
    gate.startLoad();
    assert.equal(gate.isOpenCurrent(openSeq), true);

    gate.reset();
    assert.equal(gate.isOpenCurrent(openSeq), false);
    const nextLoad = gate.startLoad();
    assert.equal(gate.isLoadCurrent(nextLoad), true);
  });

  it("loads meeting access with me, prepared_by, and none grant role", async () => {
    const seenUrls: string[] = [];
    const data = await loadMeetingAccess("20261222_090000_ab12cd", async <T>(url: string) => {
      seenUrls.push(url);
      return {
        ok: true,
        me: "preparer-id-001",
        session_id: "20261222_090000_ab12cd",
        owner: "recorder-id-002",
        prepared_by: { id: "preparer-id-001", name: "홍길동" },
        grants: [
          { group: "team-a", role: "viewer" },
          { user: "recorder-id-002", role: "none" },
        ],
      } as T;
    });
    assert.equal(seenUrls[0], "/api/meetings/access?session_id=20261222_090000_ab12cd");
    assert.equal(data.me, "preparer-id-001");
    assert.equal(data.owner, "recorder-id-002");
    assert.deepEqual(data.prepared_by, { id: "preparer-id-001", name: "홍길동" });
    assert.equal(managerId(data.owner, data.prepared_by), "preparer-id-001");
    assert.equal(isSelf(data.me, managerId(data.owner, data.prepared_by)), true);
    assert.equal(isSelf(data.me, data.owner), false);
    assert.equal(grantKind(data.grants[0]), "group");
    assert.equal(grantSubject(data.grants[0]), "team-a");
    assert.equal(data.grants[1].role, "none");
    assert.equal(roleLabel(data.grants[1].role), "차단됨");
    assert.equal(formatPerson(data.prepared_by?.id, data.prepared_by?.name), "홍길동");

    const sent: Array<{ url: string; payload: unknown }> = [];
    const sender = async <T>(url: string, payload: unknown) => {
      sent.push({ url, payload });
      return { ok: true, grants: [] } as T;
    };
    await changeMeetingGrant("s1", "user", "viewer-id-002", "editor", sender);
    await changeMeetingGrant("s1", "group", "team-a", null, sender);
    assert.deepEqual(sent, [
      { url: "/api/meetings/access", payload: { session_id: "s1", user: "viewer-id-002", role: "editor" } },
      { url: "/api/meetings/access", payload: { session_id: "s1", group: "team-a", role: null } },
    ]);
  });

  it("loads admin meetings with me and prepared_by and audit log", async () => {
    const adminData = await loadAdminMeetings(async <T>() => ({
      ok: true,
      me: "admin-id-001",
      meetings: [{
        session_id: "s1",
        owner: "owner-id-001",
        owner_name: "김철수",
        prepared_by: { id: "prep-id-002", name: "홍길동" },
        created_at: "2026-12-22T00:00:00Z",
      }],
    }) as T);
    assert.equal(adminData.me, "admin-id-001");
    assert.equal(adminData.meetings.length, 1);
    assert.equal(adminData.meetings[0].session_id, "s1");
    assert.equal(managerId(adminData.meetings[0].owner, adminData.meetings[0].prepared_by), "prep-id-002");

    const audit = await loadAuditLog("2026-12", async <T>(url: string) => {
      assert.equal(url, "/api/meetings/access/audit?month=2026-12");
      return {
        ok: true,
        month: "2026-12",
        events: [{ at: "2026-12-22T01:00:00+00:00", actor: "admin-id-001", action: "access/grant", session_id: "s1", result: "allowed" }],
        truncated: true,
      } as T;
    });
    assert.equal(audit.truncated, true);
    assert.equal(audit.events.length, 1);
  });

  it("loads approval state and requires reason on reject", async () => {
    const approval = await loadApproval("s1", 2, async <T>(url: string) => {
      assert.equal(url, "/api/meetings/approval?session_id=s1&version=2");
      return {
        ok: true,
        session_id: "s1",
        version: 2,
        sha256: "abc123",
        required: true,
        state: "pending",
        can_decide: true,
        decisions: [],
      } as T;
    });
    assert.equal(approval.state, "pending");
    assert.equal(approval.can_decide, true);

    await assert.rejects(
      () => decideApproval("s1", 2, "abc123", "rejected", "   ", async () => {
        throw new Error("should not be called");
      }),
      /사유/,
    );

    const sent: unknown[] = [];
    const state = await decideApproval("s1", 2, "abc123", "rejected", "  수정 필요  ", async <T>(_u: string, p: unknown) => {
      sent.push(p);
      return { ok: true, state: "rejected" } as T;
    });
    assert.equal(state, "rejected");
    assert.deepEqual(sent, [{
      session_id: "s1",
      version: 2,
      sha256: "abc123",
      decision: "rejected",
      reason: "수정 필요",
    }]);
  });

  it("formats Korean audit actions, results, timestamps, and error labels", () => {
    assert.equal(formatAuditAction("access/grant"), "권한 추가");
    assert.equal(formatAuditAction("access/revoke"), "권한 삭제");
    assert.equal(formatAuditAction("approval/approved"), "승인");
    assert.equal(formatAuditAction("recovery/status"), "복구 상태 조회");
    assert.equal(formatAuditAction("relay-seen"), "중계 확인");
    assert.equal(formatAuditAction("pause"), "녹음 일시정지");
    assert.equal(formatAuditAction("caption-input/frame"), "실시간 자막 입력");
    assert.equal(formatAuditAction("captions/translation"), "자막 번역");
    assert.equal(formatAuditAction("review/resume"), "검토 이어하기");
    assert.equal(formatAuditAction("minutes/share-brief"), "공유 요약 조회");
    assert.equal(formatAuditAction("minutes/share-brief/save"), "공유 요약 저장");
    assert.equal(formatAuditAction("unknown/custom"), "기타 작업");
    assert.equal(formatAuditResult("allowed"), "허용");
    assert.equal(formatAuditResult("denied"), "거절");
    assert.equal(formatAuditResult("failed"), "실패");
    assert.match(formatTimestamp("2026-12-22T01:02:03+00:00"), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
    assert.equal(formatTimestamp("not-a-date"), "not-a-date");
    assert.equal(formatTimestamp(undefined), "-");

    const reqErr = new ApiError("승인 필요", 409, { ok: false, block: "approval-required" });
    const chgErr = new ApiError("변경됨", 409, { ok: false, block: "changed" });
    assert.equal(isApprovalRequiredError(reqErr), true);
    assert.equal(isApprovalRequiredError(chgErr), false);
    assert.equal(isApprovalChangedError(chgErr), true);
    assert.equal(roleLabel("viewer"), "열람");
    assert.equal(roleLabel("editor"), "편집");
    assert.equal(roleLabel("none"), "차단됨");
    assert.equal(roleLabel(null), "권한 삭제");
    assert.deepEqual(approvalStateMeta("pending"), { label: "승인 대기", tone: "warn" });
    assert.deepEqual(approvalStateMeta("approved"), { label: "승인됨", tone: "brand" });
    assert.deepEqual(approvalStateMeta("rejected"), { label: "반려됨", tone: "danger" });
    assert.equal(isValidMonth("2026-12"), true);
    assert.equal(isValidMonth("2026-1"), false);
    assert.equal(currentUtcMonth(new Date("2026-01-15T00:00:00Z")), "2026-01");
  });

  it("schedules automatic retry after transient detection failure and clears when settled", async () => {
    const scheduled: Array<{ fn: () => void; delay: number }> = [];
    const origSetTimeout = globalThis.setTimeout;
    const origClearTimeout = globalThis.clearTimeout;
    globalThis.setTimeout = ((fn: () => void, delay?: number) => {
      const handle = { id: scheduled.length + 1, unref() {} };
      scheduled.push({ fn, delay: delay ?? 0 });
      return handle as unknown as ReturnType<typeof setTimeout>;
    }) as typeof setTimeout;
    globalThis.clearTimeout = (() => {}) as typeof clearTimeout;
    try {
      let attempt = 0;
      const fetcher = async <T>(url: string) => {
        attempt += 1;
        if (attempt === 1) throw new ApiError("bad gateway", 502, {});
        if (url === "/api/meetings/live") return { ok: true, screens: 1, editing: 0 } as T;
        throw new ApiError("forbidden", 403, {});
      };
      await detectAccessMode(fetcher);
      assert.equal(accessStore.get().mode, "unknown");
      assert.equal(scheduled.length, 1);
      assert.equal(scheduled[0].delay, 5000);

      scheduled[0].fn();
      await new Promise<void>((resolve) => origSetTimeout(resolve, 0));
      assert.equal(accessStore.get().mode, "on");
      assert.equal(accessStore.get().adminChecked, true);
      assert.equal(accessStore.get().isAdmin, false);
      assert.equal(scheduled.length, 1);
    } finally {
      globalThis.setTimeout = origSetTimeout;
      globalThis.clearTimeout = origClearTimeout;
    }
  });

  it("does not schedule retry when cancelAccessModeRetry is called during an in-flight request", async () => {
    const scheduled: Array<{ fn: () => void; delay: number }> = [];
    const origSetTimeout = globalThis.setTimeout;
    const origClearTimeout = globalThis.clearTimeout;
    globalThis.setTimeout = ((fn: () => void, delay?: number) => {
      const handle = { id: scheduled.length + 1, unref() {} };
      scheduled.push({ fn, delay: delay ?? 0 });
      return handle as unknown as ReturnType<typeof setTimeout>;
    }) as typeof setTimeout;
    globalThis.clearTimeout = (() => {}) as typeof clearTimeout;
    try {
      let rejectRequest: ((err: unknown) => void) | null = null;
      const inFlight = detectAccessMode(
        () => new Promise((_, reject) => { rejectRequest = reject; }),
      );
      cancelAccessModeRetry();
      assert.ok(rejectRequest);
      (rejectRequest as (err: unknown) => void)(new ApiError("bad gateway", 502, {}));
      await inFlight;

      assert.equal(accessStore.get().mode, "unknown");
      assert.equal(accessStore.get().detecting, false);
      assert.equal(scheduled.length, 0);

      await detectAccessMode(async () => {
        throw new ApiError("bad gateway", 502, {});
      });
      assert.equal(scheduled.length, 1);
      assert.equal(scheduled[0].delay, 5000);
    } finally {
      globalThis.setTimeout = origSetTimeout;
      globalThis.clearTimeout = origClearTimeout;
    }
  });

  it("keeps retry scheduling when a concurrent non-retry detectAccessMode joins an in-flight request", async () => {
    const scheduled: Array<{ fn: () => void; delay: number }> = [];
    const origSetTimeout = globalThis.setTimeout;
    const origClearTimeout = globalThis.clearTimeout;
    globalThis.setTimeout = ((fn: () => void, delay?: number) => {
      const handle = { id: scheduled.length + 1, unref() {} };
      scheduled.push({ fn, delay: delay ?? 0 });
      return handle as unknown as ReturnType<typeof setTimeout>;
    }) as typeof setTimeout;
    globalThis.clearTimeout = (() => {}) as typeof clearTimeout;
    try {
      let rejectRequest: ((err: unknown) => void) | null = null;
      const first = detectAccessMode(
        () => new Promise((_, reject) => { rejectRequest = reject; }),
      );
      const joined = detectAccessMode(async () => {
        throw new Error("should reuse in-flight request");
      });
      assert.ok(rejectRequest);
      (rejectRequest as (err: unknown) => void)(new ApiError("bad gateway", 502, {}));
      await Promise.all([first, joined]);

      assert.equal(accessStore.get().mode, "unknown");
      assert.equal(accessStore.get().detecting, false);
      assert.equal(scheduled.length, 1);
      assert.equal(scheduled[0].delay, 5000);
    } finally {
      globalThis.setTimeout = origSetTimeout;
      globalThis.clearTimeout = origClearTimeout;
    }
  });

  it("prevents saving viewer role for the recorder of a prepared meeting", () => {
    const prep = { id: "preparer-id-001", name: "홍길동" };
    assert.equal(isRecorderOfPreparedMeeting("user", "recorder-id-002", "recorder-id-002", prep), true);
    assert.equal(isRecorderOfPreparedMeeting("group", "recorder-id-002", "recorder-id-002", prep), false);
    assert.equal(isRecorderOfPreparedMeeting("user", "other-id-003", "recorder-id-002", prep), false);
    assert.equal(isRecorderOfPreparedMeeting("user", "recorder-id-002", "recorder-id-002", null), false);

    assert.deepEqual(roleChoicesFor("user", "recorder-id-002", "recorder-id-002", prep), ["editor"]);
    assert.deepEqual(roleChoicesFor("user", "other-id-003", "recorder-id-002", prep), ["viewer", "editor"]);
    assert.deepEqual(roleChoicesFor("group", "team-a", "recorder-id-002", prep), ["viewer", "editor"]);

    assert.match(validateGrantRole("user", "recorder-id-002", "viewer", "recorder-id-002", prep) ?? "", /열람으로 낮출 수 없습니다/);
    assert.equal(validateGrantRole("user", "recorder-id-002", "editor", "recorder-id-002", prep), null);
    assert.equal(validateGrantRole("user", "recorder-id-002", null, "recorder-id-002", prep), null);
    assert.equal(validateGrantRole("user", "other-id-003", "viewer", "recorder-id-002", prep), null);
  });
});
