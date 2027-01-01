// 상시 연결(/api/meetings/ws)의 판단 부분. 화면·소켓과 떨어진 순수 함수라 live-core.test.ts가 시험한다.

export const SCREEN_PROTOCOL = 3;

/** 화면이 보는 회의 하나의 요약(서버 realminute.live.SUMMARY_KEYS). */
export interface LiveSummary {
  session_id: string;
  note_revision?: string;
  title?: string | null;
  meeting_date?: string | null;
  meeting_time?: string | null;
  owner?: string | null;
  owner_name?: string | null;
  status?: string | null;
  transcribe_status?: string | null;
  review_stage?: string | null;
  minutes_current_version?: number | null;
  recording_source?: string | null;
  project?: string | null;
  project_id?: string | null;
  project_source?: string | null;
  /** "manual": the recording ended on its device; "auto": the server ended it. */
  stop_reason?: string | null;
  /** Backup recordings attached to this meeting (#314). */
  backup_sources?: BackupSource[] | null;
  /** 끊긴 녹음(#626): 서버가 끝내지 않고 알린다. 목록·회의 화면이 실시간으로 바뀌고 알림을 보낸다. */
  recording_stalled?: boolean;
  paused_end_allowed?: boolean;
  audio_silence_sec?: number | null;
  paused?: boolean;
  relay_sealed?: boolean;
  recording_finish_requested?: RecordingFinishRequest | null;
  recording_finish_pending?: boolean;
  recording_upload_complete?: boolean;
  recording_finish_unverified?: boolean;
  recording_finish_acknowledged?: boolean;
  recording_finish_main_unverified?: boolean;
}

export interface RecordingFinishRequest {
  at: string;
  by: string;
}

export interface DeviceRecovery {
  candidate_id: string;
}

/** A second device's recording of the same meeting (server recording/backups.py). */
export interface BackupSource {
  session_id: string;
  recording_started_at?: string;
  received_chunks?: number;
  owner_name?: string;
  status?: string;
  upload_complete?: boolean;
  paused?: boolean;
  recording_stalled?: boolean;
  relay_sealed?: boolean;
  finish_pending?: boolean;
  recording_finish_unverified?: boolean;
  recording_finish_acknowledged?: boolean;
  device_recovery?: DeviceRecovery;
}

/** 열린 화면 하나가 있는 곳(서버 Hub.presence people). who는 사람마다 같은 짧은 해시, color는 팔레트 번호. */
export interface PresenceEntry {
  recording?: { sid: string; paused: boolean };
  screen?: string;
  who: string;
  name: string;
  color: number;
  /** 보고 있는 회의. ""면 회의를 열지 않았다. */
  sid: string;
  /** 입력 중인 칸(info:venue, memo:<블록 id>, minutes). ""면 보기만 한다. */
  field: string;
}

export interface Presence {
  online: string[];
  editing: Record<string, string[]>;
  people?: PresenceEntry[];
  editing_screens?: Record<string, EditorScreen[]>;
}

export interface EditorScreen { screen: string; who: string; name: string }

/** Names are presentation only. Unknown screen identity never means self. */
export function editorsOf(presence: Presence, sid: string): EditorScreen[] {
  return presence.editing_screens?.[sid]
    ?? (presence.editing?.[sid] ?? []).map((name) => ({ screen: "", who: "", name }));
}
export function otherEditorNames(presence: Presence, sid: string, screen?: string): string[] {
  return editorsOf(presence, sid).filter((e) => !screen || e.screen !== screen)
    .map((e) => screenName(e.name, e.screen));
}
export function memoEditorsOf(presence: Presence, sid: string): Person[] {
  return peopleOf({ ...presence, people: presence.people?.filter((p) => p.sid === sid && p.field.startsWith("memo:")) });
}

export function otherMemoEditorNames(presence: Presence, sid: string, screen?: string): string[] {
  return memoEditorsOf(presence, sid).filter((p) => !screen || p.screen !== screen).map((p) => p.name);
}

export function screenName(name: string, screen?: string): string {
  return name === "이름 없음" && screen ? `익명 ${screen.slice(0, 4)}` : name;
}

/** 접속자 색(서버 live.COLORS개). app.css의 --c-p0…7: 라이트·다크마다 글자와 대비가 맞는 값이다. */
export const PALETTE_SIZE = 8;
export function personColor(color: number): string {
  return `var(--c-p${((color % PALETTE_SIZE) + PALETTE_SIZE) % PALETTE_SIZE})`;
}

/** 화면별 접속자. 이전 서버가 화면 ID를 주지 않으면 사람 ID로 묶는다. */
export type Person = PresenceEntry;

export function peopleOf(presence: Presence, meWho?: string | null): Person[] {
  const byWho = new Map<string, Person>();
  const rank = (e: PresenceEntry) => (e.field ? 2 : e.sid ? 1 : 0);
  for (const e of presence.people ?? []) {
    if (!e?.who || (e.screen ?? e.who) === meWho) continue;
    const identity = e.screen ?? e.who;
    const had = byWho.get(identity);
    if (!had || rank(e) > rank(had)) byWho.set(identity, { ...e, name: screenName(e.name, e.screen) });
  }
  return [...byWho.values()].sort((a, b) => a.name.localeCompare(b.name, "ko"));
}

/** 이 회의에서 칸마다 입력 중인 다른 사람. 탭이 여럿이면 칸마다 따로 센다. */
export function fieldHolders(presence: Presence, sid: string | null, meWho?: string | null): Map<string, Person[]> {
  const out = new Map<string, Person[]>();
  if (!sid) return out;
  const seen = new Set<string>();
  for (const e of presence.people ?? []) {
    if (!e?.who || (e.screen ?? e.who) === meWho || e.sid !== sid || !e.field || seen.has(`${e.screen ?? e.who}|${e.field}`)) continue;
    seen.add(`${e.screen ?? e.who}|${e.field}`);
    const list = out.get(e.field) ?? [];
    list.push({ ...e, name: screenName(e.name, e.screen) });
    out.set(e.field, list);
  }
  return out;
}

/** 이 회의를 열어 둔 다른 사람(목록 행의 색 점). */
export function viewersOf(presence: Presence, sid: string, meWho?: string | null): Person[] {
  return peopleOf({ ...presence, people: (presence.people ?? []).filter((e) => e.sid === sid) }, meWho);
}

/** 아바타에 보일 한두 글자. 한글 이름은 성을 뺀 끝 두 글자(구글 방식과 달리 성이 겹치기 쉬워서), 그 밖은 첫 글자. */
export function initials(name: string): string {
  const n = name.trim();
  if (!n) return "?";
  if (/^[가-힣]{3,4}$/.test(n)) return n.slice(-2);
  if (/^[가-힣]+$/.test(n)) return n.slice(0, 2);
  return n.slice(0, 1).toUpperCase();
}

/** 칸 이름을 하는 일로. */
export function fieldActivity(field: string): string {
  if (!field) return "보는 중";
  if (field === "minutes") return "회의록 고치는 중";
  if (field.startsWith("memo:")) return "메모 쓰는 중";
  if (field.startsWith("info:")) return "회의 정보 고치는 중";
  return "입력 중";
}

/**
 * up: 연결됨. connecting: 처음 붙거나 다시 붙는 중(아직 끊김으로 보지 않음).
 * down: 회의 서버(PC)에 닿지 않음 — 녹음·파일 올리기만 된다.
 * net: 이 기기의 인터넷이 끊김. poll: 서버는 살아 있는데 상시 연결만 막힘(중간 장비) — 주기 조회로 대신한다.
 */
export type LinkState = "connecting" | "up" | "down" | "net" | "poll";

const WORKING = new Set(["queued", "running", "transcribed", "authoring"]);

export function isLiveSummary(s: LiveSummary): boolean {
  return s.status === "recording" || !!s.recording_finish_pending || (s.backup_sources ?? []).some((source) => source.finish_pending)
    || s.transcribe_status === "transcribing" || WORKING.has(s.review_stage ?? "");
}

/** 다시 붙기까지 기다릴 시간(ms): 1·2·4·8초 뒤 15초마다. */
export function backoffMs(attempt: number): number {
  return Math.min(15000, 1000 * 2 ** Math.max(0, attempt));
}

/** 끊김을 알리기 전 기다리는 시간. 서버 재시작(약 20초)처럼 짧은 끊김에 띠가 깜박이지 않게 한다. */
export const DOWN_GRACE_MS = 6000;

/** 상시 연결이 끊겼을 때 서버 생존 확인에 쓰는 문서화된 조회 경로(회의 mixin이 제공). */
export const PROBE_PATH = "/api/meetings/live";

/**
 * 연결이 끊긴 뒤 PROBE_PATH 확인 결과로 상태를 정한다.
 * - 요청 자체가 실패(TypeError)하고 브라우저가 오프라인이면 이 기기 인터넷 문제(net).
 * - 응답이 왔는데 200이 아니면(클라우드가 PC에 못 닿으면 502·530 등) 회의 서버 꺼짐(down).
 * - 200이면 서버는 살아 있다: 상시 연결만 막힌 것(poll).
 * - 요청이 실패했는데 브라우저는 온라인이라고 하면 클라우드까지는 닿는지 알 수 없으므로 down으로 본다.
 */
export function classifyProbe(result: { status?: number; error?: boolean }, online: boolean): LinkState {
  if (result.error) return online ? "down" : "net";
  if (result.status === 200) return "poll";
  return "down";
}

/** 요약 하나를 「지금 진행 중」 목록에 반영한다. 끝난 회의는 뺀다. */
export function applySession(map: Record<string, LiveSummary>, s: LiveSummary): Record<string, LiveSummary> {
  const next = { ...map };
  if (isLiveSummary(s)) next[s.session_id] = { ...map[s.session_id], ...s };
  else delete next[s.session_id];
  return next;
}

/** 브라우저 주소에서 상시 연결 주소를 만든다(https면 wss). */
export function socketUrl(loc: { protocol: string; host: string }): string {
  return `${loc.protocol === "https:" ? "wss:" : "ws:"}//${loc.host}/api/meetings/ws`;
}
