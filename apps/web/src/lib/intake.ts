// 클라우드 접수(apps/intake): 회의 서버에 닿지 않을 때 파일을 작은 조각으로 맡긴다. 서버가 돌아오면
// 서버의 가져오기(`python3 -m realminute.intake pull`)가 받아 평소 올리기와 같은 순서로 처리한다.
// 접수 주소·열쇠는 서버에 닿을 때 받아 이 기기에 둔다(서버가 꺼진 뒤에도 쓰려고).
import { accountRound, currentAccountRound, INTAKE_KEY } from "./account-record.ts";
import { ApiError, getJSON } from "./api.ts";
import { config } from "./config.ts";
import { pageAccountBlocked, pageAccountConfirmed, session } from "./csrf.ts";

/** record: 녹음도 클라우드로 보낸다(서버가 켤 때만). 예전에 저장한 설정에는 없으므로 없으면 끈 것으로 본다. */
export interface IntakeCfg { url: string; key: string; expiresAt: number; record?: boolean; user?: string }

/** A key speaks for the account that fetched it, so another signed-in account must not reuse it. */
const anothers = (cfg: IntakeCfg): boolean => !!session().userId && cfg.user !== session().userId;

/** 느린 연결(초당 15KB 안팎)에서도 끊기기 전에 한 조각이 도착하는 크기. */
export const PART_BYTES = 512 * 1024;
const RECORD_KEY_SEEN = "realminute-intake-record-seen";

function save(cfg: IntakeCfg | null): void {
  try {
    if (cfg) localStorage.setItem(INTAKE_KEY, JSON.stringify(cfg));
    else localStorage.removeItem(INTAKE_KEY);
  } catch { /* 저장소를 못 쓰면 이번 창에서만 쓴다 */ }
}

let current: IntakeCfg | null = null;

function isIntakeCfg(value: unknown): value is IntakeCfg {
  if (!value || typeof value !== "object") return false;
  const cfg = value as Partial<IntakeCfg>;
  if (typeof cfg.url !== "string" || typeof cfg.key !== "string" || !cfg.key || /\s/.test(cfg.key)
    || /[\x00-\x1f\x7f]/.test(cfg.key)
    || typeof cfg.expiresAt !== "number" || !Number.isFinite(cfg.expiresAt) || cfg.expiresAt <= 0
    || (cfg.record !== undefined && typeof cfg.record !== "boolean")) return false;
  try {
    new Headers({ Authorization: `Intake ${cfg.key}` });  // Reject values Fetch cannot encode or send before reusing them.
    const url = new URL(cfg.url);
    return (url.protocol === "https:" || url.protocol === "http:")
      && !url.username && !url.password && !url.search && !url.hash;
  } catch { return false; }
}

/** 로그아웃할 때 이 기기의 열쇠를 지운다(다음 사람이 이 기기로 남의 이름으로 맡기지 않게). */
export function forgetIntake(): void {
  current = null;
  save(null);
}

/** 새 녹음을 클라우드로 보낼지. 열쇠가 있고 서버가 녹음 접수를 켰을 때만. */
export function cloudRecordingOn(): boolean {
  return cachedIntake()?.record === true;
}

/** 만료까지 이만큼 남았으면 저장된 열쇠를 그대로 쓴다. 매번 새로 받으면 30일짜리 열쇠가 쌓인다. */
export const INTAKE_KEY_REUSE_SEC = 24 * 3600;

/** 만료 한 시간 전까지의 접수 설정. 없으면 null. */
export function cachedIntake(nowSec = Date.now() / 1000): IntakeCfg | null {
  if (!current) {
    try {
      const raw = JSON.parse(localStorage.getItem(INTAKE_KEY) || "null");
      if (isIntakeCfg(raw) && !anothers(raw)) current = raw;
    } catch { /* 없음 */ }
  }
  return current && current.expiresAt - 3600 > nowSec ? current : null;
}

/** 화면 첫 진입 등에서 부른다. 쓸 만한 열쇠가 있으면 그대로 쓰고, 만료가 가까워야 서버에서 새로 받는다.
 *  401(열쇠 거절) 뒤에는 이 함수가 아니라 refreshIntake()로 반드시 새로 받는다. */
export async function ensureIntakeKey(nowSec = Date.now() / 1000): Promise<IntakeCfg | null> {
  const kept = cachedIntake(nowSec);
  if (kept && kept.expiresAt - nowSec > INTAKE_KEY_REUSE_SEC) return kept;
  return refreshIntake();
}

const INTAKE_KEY_WAIT_MS = 3000;

export type KeyAnswer = "key" | "no-record-key" | "unanswered";

const answerOf = (cfg: IntakeCfg | null): KeyAnswer => cfg?.record === true ? "key" : "no-record-key";

function rememberRecordKeySeen(seen: boolean): void {
  try {
    if (seen) localStorage.setItem(RECORD_KEY_SEEN, "1");
    else localStorage.removeItem(RECORD_KEY_SEEN);
  } catch { return; }
}

export function cloudIntakeKnown(): boolean {
  if (config.offline) return true;
  try { return localStorage.getItem(RECORD_KEY_SEEN) === "1"; } catch { return false; }
}

export async function recordKeyAnswer(waitMs = INTAKE_KEY_WAIT_MS): Promise<KeyAnswer> {
  const kept = cachedIntake();
  if (kept) return answerOf(kept);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const reply = await Promise.race([
    askIntakeOnce(), new Promise<null>((resolve) => { timer = setTimeout(() => resolve(null), waitMs); })]);
  clearTimeout(timer);
  return reply?.answered ? answerOf(reply.cfg) : "unanswered";
}

interface IntakeReply { answered: boolean; cfg: IntakeCfg | null }

export const INTAKE_KEY_FETCH_TIMEOUT_MS = 15000;

async function fetchIntake(): Promise<IntakeReply> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), INTAKE_KEY_FETCH_TIMEOUT_MS);
  const round = currentAccountRound();
  try {
    const data = await getJSON<{ ok?: boolean; enabled?: boolean; url?: string; key?: string; expires_at?: number; record?: boolean }>(
      "/api/meetings/intake-key", ctrl.signal);
    if (accountRound() !== round) return { answered: false, cfg: cachedIntake() };
    if (data.ok === true && data.enabled === false) {
      current = null;
      save(null);
      rememberRecordKeySeen(false);
      return { answered: true, cfg: null };
    }
    const next = { url: data.url, key: data.key, expiresAt: data.expires_at, record: data.record === true };
    if (data.enabled !== true || !isIntakeCfg(next)) {
      const portalPage = data.ok !== true;
      return { answered: !portalPage, cfg: cachedIntake() };
    }
    current = { ...next, url: next.url.replace(/\/+$/, ""), ...(session().userId ? { user: session().userId } : {}) };
    save(current);
    rememberRecordKeySeen(current.record === true);
    return { answered: true, cfg: current };
  } catch (err) {
    const hostWithoutEndpoint = err instanceof ApiError && err.status === 404;
    return { answered: hostWithoutEndpoint, cfg: cachedIntake() };
  } finally {
    clearTimeout(timer);
  }
}

let asking: Promise<IntakeReply> | null = null;
function askIntakeOnce(): Promise<IntakeReply> {
  asking ??= fetchIntake().finally(() => { asking = null; });
  return asking;
}

export async function refreshIntake(): Promise<IntakeCfg | null> {
  return (await askIntakeOnce()).cfg;
}

/** 접수 요청 한 번을 기다리는 최대 시간. 화면이 꺼진 사이 멈춘 요청은 답도 오류도 없이 남을 수 있다(iOS). */
export const INTAKE_CALL_TIMEOUT_MS = 60000;
const inflight = new Set<{ ctrl: AbortController; at: number }>();
let hiddenAt = 0;
if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { hiddenAt = Date.now(); return; }
    // 화면이 꺼지기 전에 시작한 요청은 멈춘 채일 수 있다. 바로 끊어 다시 보내게 한다(AbortError는 재시도 대상).
    for (const r of inflight) if (r.at <= hiddenAt) r.ctrl.abort();
  });
}

async function call(
  cfg: IntakeCfg, method: string, path: string, body?: BodyInit, headers: Record<string, string> = {},
): Promise<Record<string, any>> {
  if ((pageAccountBlocked() && !await pageAccountConfirmed()) || anothers(cfg)) throw new ApiError("로그인한 뒤 다시 시도하세요.", 401, {});
  const req = { ctrl: new AbortController(), at: Date.now() };
  inflight.add(req);
  const timer = setTimeout(() => req.ctrl.abort(), INTAKE_CALL_TIMEOUT_MS);
  let resp: Response;
  let data: Record<string, any> | null = null;
  try {
    resp = await fetch(`${cfg.url}/intake/v1/items/${path}`, {
      method, body, headers: { Authorization: `Intake ${cfg.key}`, ...headers }, signal: req.ctrl.signal,
    });
    try { data = await resp.json(); } catch (err) {
      if ((err as Error)?.name === "AbortError") throw err;  // 본문을 받다 끊겼다: 다시 보낸다
      /* JSON이 아니다 */
    }
  } finally {
    clearTimeout(timer);
    inflight.delete(req);
  }
  // 접수가 아닌 곳이 답했다(호텔 와이파이 로그인 화면·중계 오류 화면 등): 연결 문제로 보고 다시 보낸다.
  if (!data || typeof data !== "object") throw new ApiError(`클라우드에 닿지 않았습니다 (${resp.status})`, 0, {});
  if (!resp.ok || !data.ok) throw new ApiError(data.error ?? `클라우드로 보내지 못했습니다 (${resp.status})`, resp.status, data);
  return data;
}

export async function sha256Hex(blob: Blob): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export type IntakeMeta =
  | { kind: "upload"; upload_query: string; mime_type: string; steps: { path: string; body: Record<string, unknown> }[] }
  | ({ kind: "photo" | "attachment"; filename: string; mime_type: string } & ({ session_id: string } | { item: string }));

/** 파일을 조각으로 보내고 봉인한다. 이미 받은 조각은 건너뛴다(다시 열어 이어 보낼 때).
 *  연결 문제는 `send`(보통 untilSent)가 기다렸다 다시 보낸다. 열쇠가 만료(401)되면 새 열쇠를 받아 본다. */
export async function sendViaIntake(
  cfg: IntakeCfg, id: string, file: Blob, meta: IntakeMeta,
  send: <T>(fn: () => Promise<T>) => Promise<T>,
  onProgress: (sent: number, total: number) => void = () => {},
): Promise<void> {
  let live = cfg;
  const withKey = <T>(fn: (c: IntakeCfg) => Promise<T>) => send(async () => {
    try {
      return await fn(live);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) live = (await refreshIntake()) ?? live;
      throw err;
    }
  });
  const total = Math.max(1, Math.ceil(file.size / PART_BYTES));
  const status = await withKey((c) => call(c, "GET", id));
  if (status.sealed) return;
  const have = new Set<number>(Array.isArray(status.parts) ? status.parts : []);
  const sha256 = await sha256Hex(file);
  for (;;) {
    for (let seq = 0; seq < total; seq++) {
      if (have.has(seq)) continue;
      const part = file.slice(seq * PART_BYTES, (seq + 1) * PART_BYTES);
      await withKey((c) => call(c, "PUT", `${id}/parts/${seq}`, part));
      have.add(seq);
      onProgress(have.size, total);
    }
    try {
      await withKey((c) => call(c, "POST", `${id}/seal`, JSON.stringify({ parts: total, bytes: file.size, sha256, meta })));
      return;
    } catch (err) {
      // 보냈다고 여긴 조각이 실제로는 없다(예: 응답만 잃은 경우): 빠진 번호를 다시 보낸다.
      const missing = err instanceof ApiError && err.data?.block === "parts-missing" ? err.data.missing : null;
      if (!Array.isArray(missing) || missing.length === 0) throw err;
      for (const seq of missing) have.delete(seq);
    }
  }
}


/* ---------------- 클라우드 녹음 ---------------- */
// 녹음은 시작 정보(start)를 먼저 남기고 1초 조각을 보낸다. 서버(가져오기)는 녹음하는 동안에도 조각을 받아
// 세션에 넣고, 연 세션 번호를 접수에 적어 둔다. 마칠 때 봉인하며 서버가 이어 할 일(after)을 정한다.

export type RetryPolicy = <T>(fn: () => Promise<T>) => Promise<T>;

export const awaitingKey = (err: unknown) => err instanceof ApiError && err.data.block === "no-key";

const keyPending = () => new ApiError("녹음은 이 기기에 저장돼 있습니다. 보낼 수 있게 되면 자동으로 보냅니다.", 0, { block: "no-key" });

export async function answeredIntake(): Promise<IntakeCfg | null> {
  if (await recordKeyAnswer() === "unanswered") throw keyPending();
  return cachedIntake();
}

const INTAKE_OFF_TEXT = "서버가 녹음을 클라우드로 받지 않아 보내지 않았습니다.";

export function intakeSender(retry: RetryPolicy, startedWithoutKey = false) {
  let live: IntakeCfg | null = null;
  let needsRecordKey = startedWithoutKey;
  let intakeOff: ApiError | null = null;
  return (method: string, path: string, body?: BodyInit, headers?: Record<string, string>) => retry(async () => {
    if (intakeOff) throw intakeOff;
    if (needsRecordKey) {
      if (await recordKeyAnswer() === "no-record-key") {
        throw (intakeOff = new ApiError(INTAKE_OFF_TEXT, 409, { block: "intake-off", error: INTAKE_OFF_TEXT }));
      }
      live = cachedIntake();
      if (!live) throw keyPending();
      needsRecordKey = false;
    }
    live ??= cachedIntake(0);
    if (!live) throw new Error("클라우드로 보낼 권한을 확인하지 못했습니다. 서버에 연결됐을 때 다시 로그인하세요.");
    try {
      return await call(live, method, path, body, headers);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) live = (await refreshIntake()) ?? live;
      throw err;
    }
  });
}
export type IntakeSender = ReturnType<typeof intakeSender>;

export interface RecordingSealMeta {
  /** transcribe = 서버가 마치고 회의록을 요청, stop = 마치기만(짧은 녹음), discard = 휴지통으로(취소),
   *  client = 마치기만 하고 기기가 이어 한다(참고 파일을 붙인 뒤 회의록 요청). */
  after: "transcribe" | "stop" | "discard" | "client";
  produced: number;
  duration_seconds: number;
  start: Record<string, unknown>;
  stop?: Record<string, unknown>;
  transcribe?: Record<string, unknown>;
}

export const startRecordingItem = (s: IntakeSender, id: string, start: Record<string, unknown>) =>
  s("PUT", `${id}/start`, JSON.stringify({ kind: "recording", start }));
/** 일시정지 표시를 접수에 남긴다(서버가 꺼져 있어도 된다). 서버의 가져오기가 읽어 끊김으로 보지 않게 한다. 옛 Worker는 405로 답한다. */
export const setRecordingPause = (s: IntakeSender, id: string, paused: boolean, relayResumeId?: string) =>
  s("PUT", `${id}/pause`, JSON.stringify({ paused, relay_resume_id: relayResumeId }));
export const putRecordingPart = (s: IntakeSender, id: string, seq: number, blob: Blob) =>
  s("PUT", `${id}/parts/${seq}`, blob);
/** 조각 묶음 본문: 조각마다 [seq u32 big-endian][길이 u32 big-endian][바이트]를 이어 붙인다(서버 한도: 30개·약 4MiB). */
export function encodeParts(items: { seq: number; blob: Blob }[]): Blob {
  const pieces: BlobPart[] = [];
  for (const { seq, blob } of items) {
    const head = new DataView(new ArrayBuffer(8));
    head.setUint32(0, seq);
    head.setUint32(4, blob.size);
    pieces.push(head.buffer, blob);
  }
  return new Blob(pieces);
}
/** 1초 조각 여러 개를 한 번에 보낸다. 옛 접수(묶음을 모름)는 405/404로 답한다 — 부르는 쪽이 bundleUnsupported로 알아본다. */
export const putRecordingParts = (s: IntakeSender, id: string, items: { seq: number; blob: Blob }[]) =>
  s("PUT", `${id}/parts`, encodeParts(items), { "Content-Type": "application/x-realminute-parts" });
export const bundleUnsupported = (err: unknown) => err instanceof ApiError && (err.status === 405 || err.status === 404);
export const UNRECOVERABLE_LIST_MAX = 200;
export function unrecoverableFields(seqs: number[]): Record<string, unknown> {
  if (seqs.length <= UNRECOVERABLE_LIST_MAX) return { unrecoverable_chunks: seqs };
  const top = seqs.reduce((max, seq) => Math.max(max, seq), 0);
  const bits = new Uint8Array(Math.floor(top / 8) + 1);
  for (const seq of seqs) bits[seq >> 3] |= 1 << (seq & 7);
  return { unrecoverable_bitmap: btoa(String.fromCharCode(...bits)) };
}
export const sealRecordingItem = (s: IntakeSender, id: string, bytes: number, meta: RecordingSealMeta, lost: number[] = []) =>
  s("POST", `${id}/seal`, JSON.stringify({
    parts: meta.produced, bytes, sha256: null, ...(lost.length ? unrecoverableFields(lost) : {}), meta: { kind: "recording", ...meta },
  }));
/** 서버가 연 세션 번호와 서버가 다 넣었는지(done). */
export async function recordingStatus(s: IntakeSender, id: string): Promise<{ sessionId: string | null; done: boolean; sealed: boolean | null }> {
  const data = await s("GET", id);
  if (typeof data.failure === "string" && data.failure) throw new ApiError(data.failure, 422, { block: "intake-failed" });
  return { sessionId: typeof data.session_id === "string" ? data.session_id : null, done: data.done === true,
    sealed: typeof data.sealed === "boolean" ? data.sealed : null };
}
export async function cloudParts(s: IntakeSender, id: string): Promise<{ seqs: Set<number>; top: number; bytes: number } | null> {
  const data = await s("GET", id);
  const seqs = new Set<number>(Array.isArray(data.parts) ? data.parts.filter(Number.isInteger) : []);
  const top = [...seqs].reduce((m, seq) => Math.max(m, seq + 1), 0);
  return seqs.size > 0 && Number.isInteger(data.bytes) ? { seqs, top, bytes: data.bytes } : null;
}
export const intakeForgotten = (st: { sessionId: string | null; done: boolean; sealed: boolean | null }) =>
  st.sealed === false && !st.done && !st.sessionId;
