import { ApiError, errMsg, getJSON, postJSON, q } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { PROBE_PATH } from "../../lib/live-core.ts";
import { confirmNewViewers, isNewViewersError } from "../../lib/new-viewers.ts";
import { createStore } from "../../lib/store.ts";

export type AccessMode = "unknown" | "off" | "on";
export type AccessRole = "none" | "viewer" | "editor" | "outside";
export type AccessKind = "user" | "group";
export type ApprovalDecision = "approved" | "rejected";
export type ApprovalState = "pending" | "approved" | "rejected";

export interface PreparedBy {
  id: string;
  name: string;
}

export interface AccessGrant {
  user?: string;
  group?: string;
  role: AccessRole;
  name?: string;
  listen?: boolean;
  version?: number;
  until?: string;
  ineffective?: boolean;
}

export interface MeetingAccessData {
  me: string | null;
  session_id: string;
  owner: string | null;
  owner_name: string | null;
  prepared_by: PreparedBy | null;
  grants: AccessGrant[];
  private: boolean;
}

export const SHARE_DAYS = [7, 14, 30] as const;
export type ShareDays = (typeof SHARE_DAYS)[number];

export interface SharedRow {
  ref: string;
  title: string;
  until: string;
}

export interface AdminMeetingRow {
  session_id: string;
  ref: string;
  owner: string | null;
  owner_name: string | null;
  prepared_by: PreparedBy | null;
  created_at: string | null;
}

export interface AdminMeetingsData {
  me: string | null;
  meetings: AdminMeetingRow[];
}

export interface AuditEvent {
  at?: string;
  actor?: string;
  action?: string;
  session_id?: string;
  result?: string;
  actor_name?: string;
  subject?: { user?: string; group?: string; name?: string };
  role?: string | null;
  version?: string | number;
  sha256?: string;
  project?: string;
  unreadable?: boolean;
}

export interface ApprovalRecord {
  version: number;
  sha256: string;
  approver: string;
  decision: ApprovalDecision;
  reason?: string;
  at?: string;
}

export interface ApprovalData {
  session_id: string;
  version: number;
  sha256: string;
  required: boolean;
  state: ApprovalState;
  can_decide: boolean;
  decisions: ApprovalRecord[];
}

export interface AccessStoreState {
  mode: AccessMode;
  isAdmin: boolean;
  adminChecked: boolean;
  me: string | null;
  detecting: boolean;
}

export const accessStore = createStore<AccessStoreState>({
  mode: "unknown",
  isAdmin: false,
  adminChecked: false,
  me: null,
  detecting: false,
});

export function detectAccessFromLivePayload(payload: Record<string, unknown>): AccessMode {
  if (payload.ok !== true || typeof payload.screens !== "number") return "unknown";
  return "presence" in payload ? "off" : "on";
}

export function grantKind(grant: AccessGrant): AccessKind {
  return typeof grant.group === "string" ? "group" : "user";
}

export function grantSubject(grant: AccessGrant): string {
  return typeof grant.group === "string" ? grant.group : (grant.user ?? "");
}

export function currentUtcMonth(now: Date = new Date()): string {
  const year = now.getUTCFullYear();
  const month = String(now.getUTCMonth() + 1).padStart(2, "0");
  return `${year}-${month}`;
}

export function isValidMonth(month: string): boolean {
  return /^[0-9]{4}-[0-9]{2}$/.test(month);
}

export function roleLabel(role: AccessRole | null | undefined): string {
  if (role === "outside") return "회의록만 보기";
  if (role === "editor") return "편집";
  if (role === "viewer") return "열람";
  if (role === "none") return "차단됨";
  return "권한 삭제";
}

export function normalizePreparedBy(value: unknown): PreparedBy | null {
  if (!value || typeof value !== "object") return null;
  const candidate = value as { id?: unknown; name?: unknown };
  if (typeof candidate.id !== "string" || !candidate.id) return null;
  return {
    id: candidate.id,
    name: typeof candidate.name === "string" ? candidate.name : "",
  };
}

export function managerId(owner: string | null | undefined, preparedBy: PreparedBy | null | undefined): string | null {
  return preparedBy?.id || owner || null;
}

export function isSelf(me: string | null | undefined, targetId: string | null | undefined): boolean {
  return Boolean(me && targetId && me === targetId);
}

export function isRecorderOfPreparedMeeting(
  kind: AccessKind,
  subject: string,
  owner: string | null | undefined,
  preparedBy: PreparedBy | null | undefined,
): boolean {
  return kind === "user" && Boolean(preparedBy?.id && owner && preparedBy.id !== owner && subject.trim() === owner);
}

export function roleChoicesFor(
  kind: AccessKind,
  subject: string,
  owner: string | null | undefined,
  preparedBy: PreparedBy | null | undefined,
): AccessRole[] {
  return isRecorderOfPreparedMeeting(kind, subject, owner, preparedBy)
    ? ["editor"]
    : ["viewer", "editor"];
}

export function validateGrantRole(
  kind: AccessKind,
  subject: string,
  role: AccessRole | null,
  owner: string | null | undefined,
  preparedBy: PreparedBy | null | undefined,
): string | null {
  if (role === "viewer" && isRecorderOfPreparedMeeting(kind, subject, owner, preparedBy)) {
    return "녹음한 사람은 열람으로 낮출 수 없습니다. 편집을 유지하거나 권한을 삭제하세요.";
  }
  return null;
}

export function formatPerson(id: string | null | undefined, name?: string | null): string {
  return (name ?? "").trim() || ((id ?? "").trim() ? "이름 없음" : "-");
}

export function approvalStateMeta(state: ApprovalState): { label: string; tone: "warn" | "brand" | "danger" } {
  if (state === "approved") return { label: "승인됨", tone: "brand" };
  if (state === "rejected") return { label: "반려됨", tone: "danger" };
  return { label: "승인 대기", tone: "warn" };
}

const AUDIT_ACTION_LABELS: Record<string, string> = {
  "access/grant": "권한 추가",
  "access/revoke": "권한 삭제",
  "project/create": "프로젝트 만들기",
  "project/member/add": "프로젝트 구성원 추가",
  "project/member/remove": "프로젝트 구성원 제외",
  "project/creator/add": "프로젝트 만들기 권한 추가",
  "project/creator/remove": "프로젝트 만들기 권한 삭제",
  "unassigned/start": "임시 녹음 접수 시작",
  "unassigned/stop": "임시 녹음 접수 완료",
  "unassigned/assign": "녹음 주인 지정",
  "auth/bootstrap_admin": "첫 관리자 만들기",
  "auth/setup": "첫 관리자 만들기",
  "auth/signup": "계정 가입",
  "auth/invite/create": "초대 링크 만들기",
  "auth/invite/revoke": "초대 취소",
  "auth/password/change": "비밀번호 변경",
  "auth/recovery/issue": "복구 코드 발급",
  "auth/recovery/use": "복구 코드 사용",
  "auth/recovery/promote": "복구 코드로 관리자 추가",
  "auth/reset/mail": "비밀번호 재설정 메일 보내기",
  "auth/reset/create": "비밀번호 재설정 링크 발급",
  "auth/reset/complete": "비밀번호 재설정",
  "auth/reset/cli": "비밀번호 재설정(서버)",
  "auth/user/suspend": "계정 정지",
  "auth/user/reactivate": "계정 다시 사용",
  "auth/user/delete": "계정 삭제",
  "approval/approved": "승인",
  "approval/rejected": "반려",
  "live/edit": "실시간 편집",
  session: "회의 정보 조회",
  developer: "개발자 정보 조회",
  job: "작업 상태 조회",
  minutes: "회의록 조회",
  "minutes/download": "회의록 내려받기",
  "minutes/brief": "요약 조회",
  "minutes/share-brief": "공유 요약 조회",
  "minutes/share-brief/save": "공유 요약 저장",
  "minutes/review-changes": "검토 변경 조회",
  "minutes/versions": "판본 목록 조회",
  "minutes/trace": "작성 기록 내려받기",
  "minutes/html": "회의록 보기 조회",
  "minutes/edit": "회의록 수정",
  "minutes/confirm": "확정",
  "minutes/preview": "회의록 미리보기",
  "minutes/restore-shared": "공유본 복원",
  "info/undo": "정보 변경 되돌리기",
  "trim/suggest": "잘라낼 지점 조회",
  trim: "녹음 끝부분 자르기",
  transcript: "녹취 조회",
  "transcript/segments": "녹취 구간 조회",
  "transcript/highlight": "녹취 하이라이트 저장",
  "transcript/download": "녹취 내려받기",
  audio: "음성 조회",
  "recovery/status": "복구 상태 조회",
  "recovery/audio": "복구 음성 내려받기",
  "recovery/analyze": "복구 분석",
  "recovery/apply": "복구 반영",
  "wiki/status": "위키 상태 조회",
  "wiki/request": "위키 반영 요청",
  "wiki/approve": "위키 반영 승인",
  "wiki/resume": "위키 반영 이어하기",
  "wiki/withdraw": "위키에서 내리기",
  "review/resume": "검토 이어하기",
  "relay-seen": "중계 확인",
  pause: "녹음 일시정지",
  "caption-input/open": "실시간 자막 시작",
  "caption-input/frame": "실시간 자막 입력",
  "caption-input/close": "실시간 자막 종료",
  "captions/snapshot": "자막 저장",
  "captions/translation": "자막 번역",
  memo: "메모 저장",
  attachment: "첨부 조회",
  "attachment/upload": "첨부 올리기",
  "attachment/download": "첨부 내려받기",
  "attachment/delete": "첨부 삭제",
  attachments: "첨부 목록 조회",
  photo: "사진 조회",
  "photo/upload": "사진 올리기",
  "photo/download": "사진 내려받기",
  "photo/delete": "사진 삭제",
  photos: "사진 목록 조회",
  "hwpx/status": "문서 상태 조회",
  "hwpx/render": "문서 만들기",
  "hwpx/download": "문서 내려받기",
  inputs: "입력 자료 조회",
  pending: "대기 작업 조회",
  compare: "비교 조회",
  chat: "대화 조회",
  answer: "질문 답변",
  "questions/dismiss": "질문 닫기",
  revise: "수정 요청",
  cancel: "작업 취소",
  start: "녹음 시작",
  chunk: "녹음 전송",
  stop: "녹음 마치기",
  "stop-stalled": "중단 녹음 종료",
  "finalize-received": "수신 음성 마무리",
  upload: "녹음 파일 올리기",
  transcribe: "전사 요청",
  delete: "삭제",
  restore: "복원",
  discard: "버리기",
  access: "권한 조회",
  shared: "공유받은 회의록 조회",
  approval: "승인 상태 조회",
};

export function formatAuditAction(action?: string): string {
  if (!action) return "-";
  return AUDIT_ACTION_LABELS[action] ?? "기타 작업";
}

export function formatAuditResult(result?: string): string {
  if (result === "allowed") return "허용";
  if (result === "denied") return "거절";
  if (result === "failed") return "실패";
  return result || "-";
}

export function formatTimestamp(iso?: string): string {
  if (!iso) return "-";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function isApprovalRequiredError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 409 && err.data?.block === "approval-required";
}

export function isApprovalChangedError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 409 && err.data?.block === "changed";
}

export function formatAccessError(err: unknown, fallback = "요청을 처리하지 못했습니다."): string {
  if (err instanceof ApiError && typeof err.data?.error === "string" && err.data.error) return err.data.error;
  return errMsg(err) || fallback;
}

const DETECT_RETRY_DELAYS_MS = [5_000, 15_000, 30_000, 60_000];
let detectPromise: Promise<void> | null = null;
let detectRetryTimer: ReturnType<typeof setTimeout> | null = null;
let detectRetryAttempt = 0;
let detectRetryGen = 0;

function clearDetectRetryTimer(): void {
  if (detectRetryTimer !== null) {
    clearTimeout(detectRetryTimer);
    detectRetryTimer = null;
  }
}

export function cancelAccessModeRetry(): void {
  detectRetryGen += 1;
  clearDetectRetryTimer();
}

function scheduleAccessModeRetry(fetcher: <T>(url: string) => Promise<T>): void {
  clearDetectRetryTimer();
  if (detectRetryAttempt >= DETECT_RETRY_DELAYS_MS.length) return;
  const delay = DETECT_RETRY_DELAYS_MS[detectRetryAttempt];
  detectRetryAttempt += 1;
  detectRetryTimer = setTimeout(() => {
    detectRetryTimer = null;
    void detectAccessMode(fetcher, { isRetry: true });
  }, delay);
  if (typeof detectRetryTimer === "object" && detectRetryTimer !== null && "unref" in detectRetryTimer) {
    (detectRetryTimer as { unref: () => void }).unref();
  }
}

export async function detectAccessMode(
  fetcher: <T>(url: string) => Promise<T> = getJSON,
  options?: { isRetry?: boolean },
): Promise<void> {
  if (config.offline) {
    cancelAccessModeRetry();
    detectRetryAttempt = 0;
    accessStore.set({ mode: "off", isAdmin: false, adminChecked: true, detecting: false });
    return;
  }
  const current = accessStore.get();
  if (current.mode === "off" || (current.mode === "on" && current.adminChecked)) {
    cancelAccessModeRetry();
    detectRetryAttempt = 0;
    return;
  }
  if (!options?.isRetry) {
    clearDetectRetryTimer();
    detectRetryAttempt = 0;
  }
  if (detectPromise) return detectPromise;
  const retryGen = detectRetryGen;
  accessStore.set({ detecting: true });
  detectPromise = (async () => {
    let settled = false;
    try {
      let mode = accessStore.get().mode;
      if (mode === "unknown") {
        const live = await fetcher<Record<string, unknown>>(PROBE_PATH);
        mode = detectAccessFromLivePayload(live);
        if (mode === "off") {
          accessStore.set({ mode: "off", isAdmin: false, adminChecked: true, detecting: false });
          settled = true;
          return;
        }
        if (mode === "unknown") {
          accessStore.set({ mode: "unknown", detecting: false });
          return;
        }
        accessStore.set({ mode: "on" });
      }
      try {
        const list = await fetcher<{ ok: boolean; me?: string; meetings?: unknown[] }>("/api/meetings/access");
        if (list.ok === true && Array.isArray(list.meetings)) {
          accessStore.set({
            mode: "on",
            isAdmin: true,
            adminChecked: true,
            me: typeof list.me === "string" && list.me ? list.me : null,
            detecting: false,
          });
          settled = true;
        } else {
          accessStore.set({ mode: "on", adminChecked: false, detecting: false });
        }
      } catch (err) {
        if (err instanceof ApiError && (err.status === 400 || err.status === 403)) {
          accessStore.set({ mode: "on", isAdmin: false, adminChecked: true, detecting: false });
          settled = true;
        } else {
          accessStore.set({ mode: "on", adminChecked: false, detecting: false });
        }
      }
    } catch {
      accessStore.set({ detecting: false });
    } finally {
      detectPromise = null;
      if (settled) {
        clearDetectRetryTimer();
        detectRetryAttempt = 0;
      } else if (retryGen === detectRetryGen) {
        scheduleAccessModeRetry(fetcher);
      }
    }
  })();
  return detectPromise;
}

export async function loadMeetingAccess(
  sid: string,
  fetcher: <T>(url: string) => Promise<T> = getJSON,
): Promise<MeetingAccessData> {
  const data = await fetcher<{
    ok: boolean;
    me?: string | null;
    session_id: string;
    owner: string | null;
    owner_name?: string;
    prepared_by?: unknown;
    grants: AccessGrant[];
    private?: boolean;
  }>(`/api/meetings/access?${q({ session_id: sid })}`);
  return {
    me: typeof data.me === "string" && data.me ? data.me : null,
    session_id: data.session_id,
    owner: data.owner ?? null,
    owner_name: typeof data.owner_name === "string" ? data.owner_name : null,
    prepared_by: normalizePreparedBy(data.prepared_by),
    grants: Array.isArray(data.grants) ? data.grants : [],
    private: data.private === true,
  };
}

export async function changeMeetingGrant(
  sid: string,
  kind: AccessKind,
  subject: string,
  role: AccessRole | null,
  sender: <T>(url: string, payload: unknown) => Promise<T> = postJSON,
  listen = false,
  askFirst: () => Promise<boolean> = () => confirmNewViewers("share"),
): Promise<AccessGrant[] | null> {
  const payload = {
    session_id: sid,
    ...(kind === "group" ? { group: subject } : { user: subject }),
    role,
    ...(listen && role === "viewer" ? { listen: true } : {}),
  };
  const send = (body: object) => sender<{ ok: boolean; grants: AccessGrant[] }>("/api/meetings/access", body);
  const data = await send(payload).catch(async (err: unknown) => {
    if (!isNewViewersError(err)) throw err;
    return await askFirst() ? send({ ...payload, confirm_viewers: true }) : null;
  });
  if (!data) return null;
  return Array.isArray(data.grants) ? data.grants : [];
}

export async function changeMeetingShare(
  sid: string,
  user: string,
  share: { days: ShareDays; version: number } | null,
  sender: <T>(url: string, payload: unknown) => Promise<T> = postJSON,
  askFirst: () => Promise<boolean> = () => confirmNewViewers("share"),
): Promise<AccessGrant[] | null> {
  const payload = { session_id: sid, user, role: "outside", ...(share ?? { days: 0 }) };
  const send = (body: object) => sender<{ ok: boolean; grants: AccessGrant[] }>("/api/meetings/access", body);
  const data = await send(payload).catch(async (err: unknown) => {
    if (!isNewViewersError(err)) throw err;
    return await askFirst() ? send({ ...payload, confirm_viewers: true }) : null;
  });
  if (!data) return null;
  return Array.isArray(data.grants) ? data.grants : [];
}

export async function loadShared(fetcher: <T>(url: string) => Promise<T> = getJSON): Promise<SharedRow[]> {
  const data = await fetcher<{ ok: boolean; shares?: SharedRow[] }>("/api/meetings/shared");
  return Array.isArray(data.shares) ? data.shares : [];
}

export async function loadSharedMinutes(
  ref: string,
  fetcher: <T>(url: string) => Promise<T> = getJSON,
): Promise<{ title: string; until: string; html: string }> {
  return fetcher(`/api/meetings/shared?${q({ ref })}`);
}

export function shareDay(iso: string | Date): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : `${date.getMonth() + 1}월 ${date.getDate()}일`;
}

export async function loadAdminMeetings(
  fetcher: <T>(url: string) => Promise<T> = getJSON,
): Promise<AdminMeetingsData> {
  const data = await fetcher<{ ok: boolean; me?: string | null; meetings: Array<Record<string, unknown>> }>(
    "/api/meetings/access",
  );
  const meetings: AdminMeetingRow[] = Array.isArray(data.meetings)
    ? data.meetings.map((row) => ({
      session_id: typeof row.session_id === "string" ? row.session_id : "",
      ref: String(row.ref || row.session_id || ""),
      owner: typeof row.owner === "string" ? row.owner : null,
      owner_name: typeof row.owner_name === "string" ? row.owner_name : null,
      prepared_by: normalizePreparedBy(row.prepared_by),
      created_at: typeof row.created_at === "string" ? row.created_at : null,
    }))
    : [];
  return {
    me: typeof data.me === "string" && data.me ? data.me : null,
    meetings,
  };
}

export async function loadAuditLog(
  month: string,
  fetcher: <T>(url: string) => Promise<T> = getJSON,
): Promise<{ month: string; events: AuditEvent[]; truncated: boolean }> {
  const data = await fetcher<{ ok: boolean; month: string; events: AuditEvent[]; truncated: boolean }>(
    `/api/meetings/access/audit?${q({ month })}`,
  );
  return {
    month: data.month || month,
    events: Array.isArray(data.events) ? data.events : [],
    truncated: data.truncated === true,
  };
}

export async function loadApproval(
  sid: string,
  version: number | "current" = "current",
  fetcher: <T>(url: string) => Promise<T> = getJSON,
): Promise<ApprovalData> {
  const data = await fetcher<ApprovalData & { ok: boolean }>(
    `/api/meetings/approval?${q({ session_id: sid, version: String(version) })}`,
  );
  return {
    session_id: data.session_id,
    version: data.version,
    sha256: data.sha256,
    required: data.required === true,
    state: data.state === "approved" || data.state === "rejected" ? data.state : "pending",
    can_decide: data.can_decide === true,
    decisions: Array.isArray(data.decisions) ? data.decisions : [],
  };
}

export async function decideApproval(
  sid: string,
  version: number,
  sha256: string,
  decision: ApprovalDecision,
  reason: string,
  sender: <T>(url: string, payload: unknown) => Promise<T> = postJSON,
): Promise<ApprovalState> {
  const trimmed = reason.trim();
  if (decision === "rejected" && !trimmed) {
    throw new Error("반려할 때는 사유를 적어 주세요.");
  }
  const data = await sender<{ ok: boolean; state: ApprovalState }>("/api/meetings/approval", {
    session_id: sid,
    version,
    sha256,
    decision,
    reason: trimmed,
  });
  return data.state === "approved" || data.state === "rejected" ? data.state : decision;
}

export function createDialogBusyGate() {
  let openSeq = 0;
  let loadSeq = 0;
  return {
    reset() {
      openSeq += 1;
      loadSeq += 1;
    },
    startOpen() {
      return openSeq;
    },
    isOpenCurrent(seq: number) {
      return seq === openSeq;
    },
    startLoad() {
      loadSeq += 1;
      return loadSeq;
    },
    isLoadCurrent(seq: number) {
      return seq === loadSeq;
    },
  };
}

export function resetAccessStoreForTest(): void {
  cancelAccessModeRetry();
  detectRetryAttempt = 0;
  detectPromise = null;
  accessStore.set({ mode: "unknown", isAdmin: false, adminChecked: false, me: null, detecting: false });
}
