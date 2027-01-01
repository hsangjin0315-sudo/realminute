// RealMinute 클라우드 접수(intake): 회의 서버(PC)가 꺼져 있거나 연결이 끊겨도 녹음 파일을 받아 둔다.
// 기기는 파일을 작은 조각(part)으로 나눠 보내고, 끊기면 빠진 조각만 다시 보낸다. 다 보내면 봉인(seal)하며
// 서버에서 이어서 할 일(meta)을 함께 남긴다. 서버의 가져오기(`python3 -m realminute.intake pull`)가
// 봉인된 항목을 내려받아 평소 올리기 경로로 넣는다.
//
// 저장 배치(R2):
//   items/<id>/owner          처음 조각을 보낸 사람(이메일). 다른 사람의 열쇠로는 이어 보낼 수 없다.
//   items/<id>/p/<seq 6자리>   조각. 같은 번호를 다시 보내면 덮어쓴다(재전송이 안전하다).
//   items/<id>/seal.json      봉인: 조각 수·바이트·sha256·meta
//   sealed/<id>               가져갈 항목 목록
//
// 녹음(kind=recording)은 녹음하는 동안에도 서버가 가져간다. 기기는 녹음을 시작할 때 시작 정보(start)를 남기고
// 1초 조각을 보낸다. 서버는 열린 녹음 목록(open/)을 보고 세션을 열어 새 조각을 이어 넣는다. 열린 세션 번호는
// session에 적어 두어 기기가 서버 회의를 알 수 있게 한다.
//   items/<id>/start.json     녹음 시작 정보(회의 제목·언어 등)
//   items/<id>/session        서버가 연 세션 번호
//   open/<id>                 봉인 전 녹음 목록
//   items/<id>/done           서버가 다 넣었다. 기기는 이 표시를 보고 자기 사본을 지운다
//   by-session/<세션>/<id>     세션 번호로 항목을 찾는 색인(영구 삭제·복원용)
//   blocked-accounts          사용 중지·삭제 계정 목록. 서버의 가져오기가 매 회차 보낸다
import { sameText, verifyKey } from "./token.ts";

/** R2Bucket 중 이 Worker가 쓰는 부분. 시험은 메모리 구현으로 바꿔 끼운다. */
export interface Bucket {
  put(key: string, value: ArrayBuffer | string): Promise<unknown>;
  get(key: string): Promise<{ arrayBuffer(): Promise<ArrayBuffer>; text(): Promise<string> } | null>;
  head(key: string): Promise<{ size: number } | null>;
  list(opts: { prefix: string; cursor?: string; startAfter?: string; limit?: number }): Promise<{
    objects: { key: string; size: number; uploaded?: Date }[]; truncated: boolean; cursor?: string;
  }>;
  delete(keys: string | string[]): Promise<void>;
}

/** 정적 파일 묶음(Workers Static Assets). 회의 화면 빌드(apps/web/dist)를 담는다. */
export interface Assets { fetch(req: Request): Promise<Response> }

export interface Env {
  INTAKE: Bucket;
  ASSETS?: Assets;            // 있으면 회의 서버가 꺼졌을 때 화면을 대신 내보낸다
  ORIGIN?: string;            // 회의 서버 주소 바꾸기(로컬 시험용). 비우면 같은 주소의 원본(터널)
  PRODUCT_NAME?: string;
  INTAKE_KEY_SECRET: string;  // 접수 열쇠 서명 비밀값(호스트와 같은 값)
  PULL_TOKEN: string;         // 서버 가져오기용
  ALLOWED_ORIGINS?: string;   // 화면 출처, 쉼표로 구분. 비우면 같은 출처만
  PART_MAX_BYTES?: string;    // 조각 상한(기본 2 MiB)
  INTAKE_RETAIN_DAYS?: string; // 봉인 후 서버가 받지 않은 접수의 보관 일수. 비우거나 0이면 만료하지 않는다
}

/** 보관 기간(ms). 0 = 영구 보관(클라우드 공간·녹음 분량을 보기 전까지는 지우지 않는다). */
function retainMs(env: Env): number {
  const days = Number(env.INTAKE_RETAIN_DAYS);
  return Number.isFinite(days) && days > 0 ? days * 86400_000 : 0;
}

const ID_RE = /^[A-Za-z0-9-]{8,64}$/;
const isRelayResumeId = (value: unknown): value is string =>
  typeof value === "string" && value.length === 32 && /^[0-9a-f]{32}$/.test(value);
const SEQ_MAX = 99999;
const META_MAX_BYTES = 256 * 1024;
const START_MAX_BYTES = 256 * 1024;
const UNRECOVERABLE_LIST_MAX = 200;
const UNRECOVERABLE_BITMAP_MAX_BYTES = Math.ceil((SEQ_MAX + 1) / 8);
const UNRECOVERABLE_BITMAP_MAX_CHARS = 4 * Math.ceil(UNRECOVERABLE_BITMAP_MAX_BYTES / 3);
const isStrictBase64 = (text: string) => text.length % 4 === 0 && /^[A-Za-z0-9+/]*={0,2}$/.test(text);
// 묶음(parts frame): [uint32 BE 번호][uint32 BE 길이][바이트]를 이어 붙인 본문. 번호는 이어지지 않아도 된다.
// 무료 요금제 Worker는 한 요청에 하위 요청 50개까지이고 R2 동작(get·put·head·list)도 센다
// (https://developers.cloudflare.com/workers/platform/limits/ 의 Subrequests). 그래서 한 요청의 R2 동작을
// 40 안팎으로 묶는다: 기기 올리기는 revoked head·blocked get·owner get·seal get·done head·owner put + 조각 put ≤ 30 = 36,
// 가져오기는 list 1 + get ≤ 40 = 41. 무료 CPU 10ms라 한 버퍼에 복사만 하고 base64는 쓰지 않는다.
const PARTS_FRAME_TYPE = "application/x-realminute-parts";
const BATCH_MAX_PARTS = 30;
const BATCH_MAX_BYTES = 4 * 1024 * 1024;
const PULL_BATCH_DEFAULT = 30;
const PULL_BATCH_MAX = 40;
const SESSION_RE = /^[\p{L}\p{N}_.-]{1,200}$/u;
const BLOCKED_KEY = "blocked-accounts";
const BLOCKED_MAX_BYTES = 256 * 1024;
// 한 요청의 R2 동작 제한(위 Subrequests) 안에서 지운다: 목록 1 + 지우기 1 한 쌍이 최대 1000개를 치운다.
const ERASE_ROUNDS = 20;
// 기기가 녹음 중 주기적으로 남기는 마이크 사건 목록(#552): 전체 목록 매번, 서버는 가장 긴 것만 둔다.
const MIC_EVENTS_MAX_ITEMS = 30;
const MIC_EVENTS_MAX_BYTES = 32 * 1024;
const PAUSE_MAX_BYTES = MIC_EVENTS_MAX_BYTES + 32 * 1024;
const MIC_EVENT_KINDS = new Set(["zero", "quiet", "muted", "ended", "sound", "restarted", "suspended", "lost", "hidden", "end"]);
type MicEvent = { sec: number; kind: string; gap_sec?: number };

const json = (status: number, body: Record<string, unknown>, headers: HeadersInit = {}) =>
  new Response(JSON.stringify(body), {
    status, headers: { "Content-Type": "application/json; charset=utf-8", ...headers },
  });
const err = (status: number, block: string, error: string, extra: Record<string, unknown> = {}) =>
  json(status, { ok: false, block, error, ...extra });

const partKey = (id: string, seq: number) => `items/${id}/p/${String(seq).padStart(6, "0")}`;

async function listAll(bucket: Bucket, prefix: string, startAfter?: string) {
  const out: { key: string; size: number; uploaded?: Date }[] = [];
  let cursor: string | undefined;
  do {
    const page = await bucket.list(cursor ? { prefix, cursor } : { prefix, startAfter });
    out.push(...page.objects);
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
  return out;
}

async function parts(bucket: Bucket, id: string, after = -1, includeReceipt = false) {
  const prefix = `items/${id}/p/`;
  return (await listAll(bucket, prefix, after >= 0 ? partKey(id, after) : undefined))
    .map((o) => ({ seq: Number(o.key.slice(prefix.length)), size: o.size,
      ...(includeReceipt && o.uploaded ? { received_before: o.uploaded.toISOString() } : {}) }));
}

/** 묶음 본문을 조각 목록으로 푼다. 잘리거나 길이가 맞지 않으면 null. */
function parseFrame(buf: ArrayBuffer): { seq: number; data: Uint8Array }[] | null {
  const view = new DataView(buf), bytes = new Uint8Array(buf);
  const out: { seq: number; data: Uint8Array }[] = [];
  let at = 0;
  while (at < buf.byteLength) {
    if (at + 8 > buf.byteLength) return null;
    const seq = view.getUint32(at), len = view.getUint32(at + 4);
    at += 8;
    if (len > buf.byteLength - at) return null;
    out.push({ seq, data: bytes.subarray(at, at + len) });
    at += len;
  }
  return out;
}

const textOf = async (bucket: Bucket, key: string) => {
  const obj = await bucket.get(key);
  return obj ? obj.text() : null;
};

/** Match the host's clean_mic_events validity rules before ranking reports. The host rounds seconds. */
function cleanMicEvents(value: unknown): MicEvent[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const out: MicEvent[] = [];
  for (const item of value.slice(0, MIC_EVENTS_MAX_ITEMS)) {
    if (typeof item !== "object" || item === null || Array.isArray(item)) continue;
    const { sec, kind, gap_sec: gap } = item;
    if (typeof kind !== "string" || !MIC_EVENT_KINDS.has(kind)
        || typeof sec !== "number" || !Number.isFinite(sec) || sec < 0 || sec > 86400) continue;
    const event: MicEvent = { sec, kind };
    if ((kind === "suspended" || kind === "hidden")
        && typeof gap === "number" && Number.isFinite(gap) && gap >= 0 && gap <= 86400) event.gap_sec = gap;
    out.push(event);
  }
  return out;
}

async function longestMicEvents(bucket: Bucket, id: string): Promise<MicEvent[] | undefined> {
  const parse = (raw: string | null) => {
    try { return raw === null ? undefined : cleanMicEvents(JSON.parse(raw)); }
    catch { return undefined; }
  };
  // Keep reports from the previous Worker version readable during an upgrade.
  let best = parse(await textOf(bucket, `items/${id}/mic-events`));
  const prefix = `items/${id}/mic-events/`;
  const keys = (await listAll(bucket, prefix)).map((o) => o.key)
    .filter((key) => /^(?:[0-2]\d|30)$/.test(key.slice(prefix.length))).sort().reverse();
  for (const key of keys) {
    if (best !== undefined && Number(key.slice(prefix.length)) <= best.length) break;
    const candidate = parse(await textOf(bucket, key));
    if (candidate !== undefined && (best === undefined || candidate.length > best.length)) best = candidate;
  }
  return best;
}

function cors(req: Request, env: Env): Record<string, string> {
  const origin = req.headers.get("Origin") || "";
  const allowed = (env.ALLOWED_ORIGINS || "").split(",").map((s) => s.trim()).filter(Boolean);
  if (!origin || !allowed.includes(origin)) return {};
  return {
    "Access-Control-Allow-Origin": origin,
    "Access-Control-Allow-Methods": "GET, PUT, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

async function sha256Hex(value: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return [...new Uint8Array(digest)].map((v) => v.toString(16).padStart(2, "0")).join("");
}

async function logCloudAudioStored(id: string, seqs: number[]): Promise<void> {
  console.info({
    event: "intake_cloud_audio_stored", recording_ref: (await sha256Hex(id)).slice(0, 16),
    seqs, timestamp: new Date().toISOString(),
  });
}

async function intakeOwner(req: Request, env: Env): Promise<string | null> {
  const auth = req.headers.get("Authorization") || "";
  if (!auth.startsWith("Intake ")) return null;
  const token = auth.slice(7).trim();
  const email = await verifyKey(env.INTAKE_KEY_SECRET, token);
  if (!email || await env.INTAKE.head(`revoked/${await sha256Hex(token)}`)) return null;
  const blocked = await textOf(env.INTAKE, BLOCKED_KEY);
  return blocked !== null && (JSON.parse(blocked) as { blocked: string[] }).blocked.includes(email) ? null : email;
}

async function eraseItem(bucket: Bucket, id: string, keep: Set<string>): Promise<number> {
  const keys = (await listAll(bucket, `items/${id}/`)).map((o) => o.key).filter((k) => !keep.has(k));
  for (let i = 0; i < keys.length; i += 1000) await bucket.delete(keys.slice(i, i + 1000));
  await bucket.delete([`sealed/${id}`, `open/${id}`]);
  return keys.length;
}

async function markHandedOver(bucket: Bucket, id: string): Promise<void> {
  // done first: if the unlist fails the item stays listed and the puller repeats this.
  if (await bucket.head(`items/${id}/session`)) await bucket.put(`items/${id}/done`, new Date().toISOString());
  await bucket.delete([`sealed/${id}`, `open/${id}`]);
}

async function eraseWithinRequestLimit(bucket: Bucket, id: string): Promise<boolean> {
  const keep = new Set([`items/${id}/owner`, `items/${id}/session`, `items/${id}/done`]);
  let startAfter: string | undefined;
  for (let round = 0; round < ERASE_ROUNDS; round++) {
    const page = await bucket.list({ prefix: `items/${id}/`, startAfter });
    const keys = page.objects.map((o) => o.key).filter((k) => !keep.has(k));
    if (keys.length) await bucket.delete(keys);
    if (!page.truncated) return true;
    startAfter = page.objects[page.objects.length - 1].key;
  }
  return false;
}

/** Logical TTL is enforced on device reads and puller reads, without a second scheduler. */
async function expireSealed(env: Env, id: string, seal: { text(): Promise<string> } | null): Promise<boolean> {
  const bucket = env.INTAKE;
  if (await bucket.head(`items/${id}/expired`)) return true;
  const keep = retainMs(env);
  if (!seal || keep === 0 || await bucket.head(`items/${id}/done`)) return false;
  const at = Date.parse(JSON.parse(await seal.text()).sealed_at);
  if (!Number.isFinite(at) || Date.now() - at < keep) return false;
  await eraseItem(bucket, id, new Set([`items/${id}/owner`, `items/${id}/session`]));
  await bucket.put(`items/${id}/expired`, new Date().toISOString());
  return true;
}

function declaredLoss(body: Record<string, unknown>, count: number): { stored: Record<string, unknown>; seqs: Set<number> } | null {
  const list = body.unrecoverable_chunks, bitmap = body.unrecoverable_bitmap;
  const seqs = new Set<number>();
  if (list === undefined && bitmap === undefined) return { stored: {}, seqs };
  if (list !== undefined) {
    if (bitmap !== undefined || !Array.isArray(list) || list.length === 0 || list.length > UNRECOVERABLE_LIST_MAX) return null;
    for (const n of list) {
      if (!Number.isInteger(n) || n < 0 || n >= count || seqs.has(n)) return null;
      seqs.add(n);
    }
    return { stored: { unrecoverable_chunks: [...seqs].sort((a, b) => a - b) }, seqs };
  }
  if (typeof bitmap !== "string" || !bitmap || bitmap.length > UNRECOVERABLE_BITMAP_MAX_CHARS || !isStrictBase64(bitmap)) return null;
  let bits: string;
  try { bits = atob(bitmap); } catch { return null; }
  if (bits.length > UNRECOVERABLE_BITMAP_MAX_BYTES) return null;
  for (let i = 0; i < bits.length; i++) {
    for (let b = 0; b < 8; b++) {
      if (!(bits.charCodeAt(i) & (1 << b))) continue;
      if (i * 8 + b >= count) return null;
      seqs.add(i * 8 + b);
    }
  }
  return seqs.size ? { stored: { unrecoverable_bitmap: bitmap }, seqs } : null;
}

/** 기기 쪽: 조각 보내기·상태 보기·봉인. */
async function handleItem(req: Request, env: Env, id: string, rest: string[]): Promise<Response> {
  const email = await intakeOwner(req, env);
  if (!email) return err(401, "intake-key", "로그인이 만료됐습니다. 다시 로그인하세요.");
  const bucket = env.INTAKE;
  const ownerObj = await bucket.get(`items/${id}/owner`);
  const owner = ownerObj ? await ownerObj.text() : null;
  if (owner !== null && owner !== email) return err(403, "intake-owner", "다른 사람이 시작한 녹음입니다.");
  const sealObj = await bucket.get(`items/${id}/seal.json`);
  if (await expireSealed(env, id, sealObj)) return err(410, "intake-expired", "보관 기간 동안 서버가 받지 못해 클라우드의 녹음이 만료됐습니다. 이 기기의 음성으로 다시 보내세요.");
  const done = (await bucket.head(`items/${id}/done`)) !== null;
  if (done && req.method !== "GET") return err(409, "done", "서버가 이미 받아 처리한 녹음입니다.");

  if (req.method === "PUT" && rest.length === 2 && rest[0] === "parts") {
    if (!/^\d{1,5}$/.test(rest[1]) || Number(rest[1]) > SEQ_MAX) return err(400, "bad-seq", "조각 번호가 올바르지 않습니다.");
    if (sealObj) return err(409, "sealed", "이미 마친 녹음입니다.");
    const max = Number(env.PART_MAX_BYTES) || 2 * 1024 * 1024;
    const declared = Number(req.headers.get("Content-Length") || "0");
    if (declared > max) return err(413, "part-too-large", `조각은 ${max}바이트 이하로 보내세요.`);
    const body = await req.arrayBuffer();
    if (body.byteLength === 0 || body.byteLength > max) {
      return err(body.byteLength ? 413 : 400, "bad-part", "조각이 비었거나 너무 큽니다.");
    }
    if (declared && body.byteLength !== declared) {
      return err(408, "body-incomplete", "보내는 도중 연결이 끊겨 조각이 다 오지 않았습니다.");
    }
    if (owner === null) await bucket.put(`items/${id}/owner`, email);
    await bucket.put(partKey(id, Number(rest[1])), body);
    await logCloudAudioStored(id, [Number(rest[1])]);
    return json(200, { ok: true, seq: Number(rest[1]), bytes: body.byteLength });
  }

  if (req.method === "PUT" && rest.length === 1 && rest[0] === "parts") {
    // 여러 조각을 한 번에(묶음). 조각마다 따로 저장하므로 봉인·가져오기는 그대로다.
    if (sealObj) return err(409, "sealed", "이미 마친 녹음입니다.");
    const max = Number(env.PART_MAX_BYTES) || 2 * 1024 * 1024;
    const declared = Number(req.headers.get("Content-Length") || "0");
    if (declared > BATCH_MAX_BYTES) return err(413, "batch-too-large", `묶음은 ${BATCH_MAX_BYTES}바이트 이하로 보내세요.`);
    const body = await req.arrayBuffer();
    if (body.byteLength > BATCH_MAX_BYTES) return err(413, "batch-too-large", `묶음은 ${BATCH_MAX_BYTES}바이트 이하로 보내세요.`);
    if (declared && body.byteLength !== declared) {
      return err(408, "body-incomplete", "보내는 도중 연결이 끊겨 조각이 다 오지 않았습니다.");
    }
    const records = parseFrame(body);
    if (!records || records.length === 0) return err(400, "bad-frame", "묶음 형식이 올바르지 않습니다.");
    if (records.length > BATCH_MAX_PARTS) return err(413, "batch-too-many", `묶음은 조각 ${BATCH_MAX_PARTS}개 이하로 보내세요.`);
    for (const r of records) {
      if (r.seq > SEQ_MAX) return err(400, "bad-seq", "조각 번호가 올바르지 않습니다.");
      if (r.data.byteLength === 0) return err(400, "bad-part", "조각이 비었습니다.");
      if (r.data.byteLength > max) return err(413, "part-too-large", `조각은 ${max}바이트 이하로 보내세요.`);
    }
    if (owner === null) await bucket.put(`items/${id}/owner`, email);
    await Promise.all(records.map((r) => bucket.put(partKey(id, r.seq), r.data.slice().buffer)));
    await logCloudAudioStored(id, records.map((r) => r.seq));
    return json(200, { ok: true, parts: records.map((r) => ({ seq: r.seq, bytes: r.data.byteLength })) });
  }

  if (req.method === "PUT" && rest.length === 1 && rest[0] === "start") {
    // 녹음 시작 정보. 같은 내용을 다시 보내면 그대로 받는다(기기가 응답을 잃고 다시 보낼 때).
    const declared = Number(req.headers.get("Content-Length") || "0");
    if (declared > START_MAX_BYTES) return err(413, "start-too-large", "시작 정보가 너무 큽니다.");
    const raw = await req.text();
    if (raw.length > START_MAX_BYTES) return err(413, "start-too-large", "시작 정보가 너무 큽니다.");
    let body: { kind?: unknown; start?: unknown };
    try { body = JSON.parse(raw); } catch { return err(400, "bad-start", "시작 정보 형식이 올바르지 않습니다."); }
    if (body.kind !== "recording" || typeof body.start !== "object" || body.start === null || Array.isArray(body.start)) {
      return err(400, "bad-start", "시작 정보 형식이 올바르지 않습니다.");
    }
    const maker = (body.start as { device_principal?: unknown }).device_principal;
    if (maker !== undefined && maker !== await sha256Hex(email)) return err(403, "intake-owner", "녹음한 계정으로 로그인하세요.");
    const prev = await textOf(bucket, `items/${id}/start.json`);
    if (prev !== null) {
      return prev === raw ? json(200, { ok: true, again: true }) : err(409, "started", "이미 다른 내용으로 시작한 녹음입니다.");
    }
    if (sealObj) return err(409, "sealed", "이미 마친 녹음입니다.");
    if (owner === null) await bucket.put(`items/${id}/owner`, email);
    await bucket.put(`items/${id}/start.json`, raw);
    await bucket.put(`open/${id}`, new Date().toISOString());
    return json(200, { ok: true });
  }

  if (req.method === "PUT" && rest.length === 1 && rest[0] === "pause") {
    // 녹음 일시정지 표시 + 녹음 중 마이크 사건 목록(#552). paused 없이 mic_events만 와도
    // 기록만 남긴다(봉인 전 창이 닫혀도 가져오기가 매 회차 읽어 간다). 옛 기기는 paused만 보낸다.
    const declared = Number(req.headers.get("Content-Length") || "0");
    if (declared > PAUSE_MAX_BYTES) return err(413, "pause-too-large", "일시정지 정보가 너무 큽니다.");
    const raw = await req.text();
    if (raw.length > PAUSE_MAX_BYTES) return err(413, "pause-too-large", "일시정지 정보가 너무 큽니다.");
    let body: { paused?: unknown; mic_events?: unknown; relay_resume_id?: unknown };
    try { body = JSON.parse(raw); } catch { return err(400, "bad-pause", "일시정지 형식이 올바르지 않습니다."); }
    if (typeof body !== "object" || body === null || Array.isArray(body)) {
      return err(400, "bad-pause", "일시정지 형식이 올바르지 않습니다.");
    }
    const hasPaused = typeof body.paused === "boolean";
    const hasMic = body.mic_events !== undefined;
    const resumeId = body.relay_resume_id;
    if ((!hasPaused && !hasMic) || (body.paused !== undefined && !hasPaused)) {
      return err(400, "bad-pause", "일시정지 형식이 올바르지 않습니다.");
    }
    if (resumeId !== undefined && (body.paused !== false || !isRelayResumeId(resumeId))) {
      return err(400, "bad-pause", "재개 식별자 형식이 올바르지 않습니다.");
    }
    let mic: MicEvent[] | null = null;
    if (hasMic) {
      if (!Array.isArray(body.mic_events)) return err(400, "bad-pause", "사건 목록 형식이 올바르지 않습니다.");
      if (JSON.stringify(body.mic_events).length > MIC_EVENTS_MAX_BYTES) {
        return err(413, "mic-too-large", "사건 목록이 너무 큽니다.");
      }
      mic = cleanMicEvents(body.mic_events)!;
    }
    if (sealObj) return err(409, "sealed", "이미 마친 녹음입니다.");
    if (owner === null) await bucket.put(`items/${id}/owner`, email);
    if (hasPaused) await bucket.put(`items/${id}/pause`, body.paused ? "1" : resumeId ?? "0");
    // Bounded count slots (0..30): reordered/concurrent shorter writes cannot erase a longer report.
    // No read/compare/write or isolate-local lock; the puller selects the longest persisted valid list.
    if (mic !== null) await bucket.put(`items/${id}/mic-events/${String(mic.length).padStart(2, "0")}`, JSON.stringify(mic));
    return json(200, { ok: true, ...(hasPaused ? { paused: body.paused } : {}),
      ...(resumeId !== undefined ? { relay_resume_id: resumeId } : {}),
      ...(mic !== null ? { mic_kept: true } : {}) });
  }

  if (req.method === "GET" && rest.length === 0) {
    if (owner === null) return json(200, { ok: true, parts: [], bytes: 0, sealed: false });
    const got = await parts(bucket, id);
    const session = await textOf(bucket, `items/${id}/session`);
    const failure = await textOf(bucket, `items/${id}/failure`);
    const sealedAt = sealObj ? Date.parse(JSON.parse(await sealObj.text()).sealed_at) : NaN;
    return json(200, {
      ok: true, parts: got.map((p) => p.seq), bytes: got.reduce((n, p) => n + p.size, 0), sealed: !!sealObj || done,
      ...(session ? { session_id: session } : {}), ...(done ? { done: true } : {}),
      ...(failure ? { failure } : {}),
      ...(Number.isFinite(sealedAt) && retainMs(env) > 0 ? { expires_at: new Date(sealedAt + retainMs(env)).toISOString() } : {}),
    });
  }

  if (req.method === "POST" && rest.length === 1 && rest[0] === "seal") {
    const declared = Number(req.headers.get("Content-Length") || "0");
    if (declared > META_MAX_BYTES) return err(413, "meta-too-large", "봉인 정보가 너무 큽니다.");
    const raw = await req.text();
    if (raw.length > META_MAX_BYTES) return err(413, "meta-too-large", "봉인 정보가 너무 큽니다.");
    let body: { parts?: unknown; bytes?: unknown; sha256?: unknown; meta?: unknown; unrecoverable_chunks?: unknown; unrecoverable_bitmap?: unknown };
    try { body = JSON.parse(raw); } catch { return err(400, "bad-seal", "봉인 형식이 올바르지 않습니다."); }
    const count = body.parts, bytes = body.bytes;
    const sha = body.sha256 ?? null;
    if (!Number.isInteger(count) || (count as number) < 1 || (count as number) > SEQ_MAX + 1
        || !Number.isInteger(bytes) || (bytes as number) < 1
        || (sha !== null && !(typeof sha === "string" && /^[0-9a-f]{64}$/.test(sha)))
        || typeof body.meta !== "object" || body.meta === null || Array.isArray(body.meta)) {
      return err(400, "bad-seal", "봉인 형식이 올바르지 않습니다.");
    }
    const loss = declaredLoss(body, count as number);
    if (!loss) return err(400, "bad-seal", "봉인 형식이 올바르지 않습니다.");
    if (sealObj) {
      const prev = JSON.parse(await sealObj.text());
      if (prev.parts === count && prev.bytes === bytes && prev.sha256 === sha) return json(200, { ok: true, sealed: true, again: true });
      return err(409, "sealed", "이미 다른 내용으로 마친 녹음입니다.");
    }
    const got = await parts(bucket, id);
    const have = new Set(got.map((p) => p.seq));
    const missing: number[] = [];
    for (let i = 0; i < (count as number) && missing.length < 50; i++) if (!have.has(i) && !loss.seqs.has(i)) missing.push(i);
    const extra = got.filter((p) => p.seq >= (count as number)).map((p) => p.seq);
    const held = got.filter((p) => loss.seqs.has(p.seq)).map((p) => p.seq).slice(0, 50);
    const total = got.filter((p) => p.seq < (count as number)).reduce((n, p) => n + p.size, 0);
    if (missing.length || extra.length || held.length) {
      return err(409, "parts-missing", "빠진 음성이 있어 녹음을 마치지 못했습니다.", { missing, extra, ...(held.length ? { held } : {}) });
    }
    if (total !== bytes) return err(409, "bytes-mismatch", "받은 크기가 맞지 않아 녹음을 마치지 못했습니다.", { bytes: total });
    const seal = { id, owner: email, parts: count, bytes, sha256: sha, ...loss.stored, meta: body.meta, sealed_at: new Date().toISOString() };
    await bucket.put(`items/${id}/seal.json`, JSON.stringify(seal));
    await bucket.put(`sealed/${id}`, "");
    await bucket.delete(`open/${id}`);
    return json(200, { ok: true, sealed: true });
  }
  return err(405, "method", "지원하지 않는 요청입니다.");
}

async function handlePull(req: Request, env: Env, rest: string[]): Promise<Response> {
  const auth = req.headers.get("Authorization") || "";
  if (!env.PULL_TOKEN || !(await sameText(auth, `Bearer ${env.PULL_TOKEN}`))) return err(401, "pull-token", "unauthorized");
  const bucket = env.INTAKE;
  if (req.method === "GET" && rest.length === 0) {
    const ids = (await listAll(bucket, "sealed/")).map((o) => o.key.slice("sealed/".length));
    return json(200, { ok: true, items: ids });
  }
  if (req.method === "GET" && rest.length === 1 && rest[0] === "open") {
    const ids = (await listAll(bucket, "open/")).map((o) => o.key.slice("open/".length));
    return json(200, { ok: true, items: ids });
  }
  if (req.method === "PUT" && rest.length === 1 && rest[0] === BLOCKED_KEY) {
    const raw = await req.text();
    let body: { version?: unknown; blocked?: unknown } | null = null;
    try { if (raw.length <= BLOCKED_MAX_BYTES) body = JSON.parse(raw); } catch {}
    const version = body?.version, list = body?.blocked;
    if (!Number.isSafeInteger(version) || !Array.isArray(list) || !list.every((v) => typeof v === "string" && v)) {
      return err(400, "bad-blocked", "invalid blocked list");
    }
    const next = [...new Set(list as string[])].sort();
    const stored = await textOf(bucket, BLOCKED_KEY);
    const prev = stored === null ? { version: 0, blocked: [] as string[] }
      : JSON.parse(stored) as { version: number; blocked: string[] };
    // A list read earlier than the stored one must not undo a later suspend or reactivation.
    if ((version as number) < prev.version) return json(200, { ok: true, stale: true });
    if (JSON.stringify(next) !== JSON.stringify(prev.blocked)) {
      await bucket.put(BLOCKED_KEY, JSON.stringify({ version, blocked: next }));
    }
    return json(200, { ok: true });
  }
  if (req.method === "POST" && rest.length === 1 && rest[0] === "revoke-key") {
    let body: { key?: unknown };
    try { body = JSON.parse(await req.text()); } catch { return err(400, "bad-key", "invalid key"); }
    if (typeof body.key !== "string" || body.key.length > 4096 || !(await verifyKey(env.INTAKE_KEY_SECRET, body.key))) return err(400, "bad-key", "invalid key");
    await bucket.put(`revoked/${await sha256Hex(body.key)}`, new Date().toISOString());
    return json(200, { ok: true, revoked: true });
  }
  if (rest.length === 2 && rest[0] === "by-session") {
    let sid: string;
    try { sid = decodeURIComponent(rest[1]); } catch { return err(400, "bad-session", "bad session id"); }
    if (!SESSION_RE.test(sid)) return err(400, "bad-session", "bad session id");
    const prefix = `by-session/${sid}/`;
    const links = (await bucket.list({ prefix })).objects.map((o) => o.key);
    if (req.method === "GET") return json(200, { ok: true, items: links.map((k) => k.slice(prefix.length)) });
    if (req.method !== "DELETE") return err(405, "method", "unsupported");
    if (links.length === 0) return json(200, { ok: true, complete: true });
    const item = links[0].slice(prefix.length);
    const erased = await eraseWithinRequestLimit(bucket, item);
    if (erased) await bucket.delete([links[0], `sealed/${item}`, `open/${item}`]);
    return json(200, { ok: true, complete: erased && links.length === 1 });
  }
  const id = rest[0];
  if (!ID_RE.test(id)) return err(400, "bad-id", "bad id");
  if (req.method === "GET" && rest.length === 1) {
    const seal = await bucket.get(`items/${id}/seal.json`);
    if (await expireSealed(env, id, seal)) return err(410, "intake-expired", "클라우드의 녹음이 보관 기간을 지나 만료됐습니다.");
    return seal ? json(200, { ok: true, seal: JSON.parse(await seal.text()) }) : err(404, "not-sealed", "not sealed");
  }
  if (req.method === "PUT" && rest.length === 2 && rest[1] === "failure") {
    let body: { error?: unknown };
    try { body = JSON.parse(await req.text()); } catch { return err(400, "bad-failure", "invalid failure"); }
    if (typeof body.error !== "string" || !body.error || body.error.length > 1000) return err(400, "bad-failure", "invalid failure");
    await bucket.put(`items/${id}/failure`, body.error);
    return json(200, { ok: true });
  }
  if (req.method === "GET" && rest.length === 2 && rest[1] === "start") {
    const start = await textOf(bucket, `items/${id}/start.json`);
    if (!start) return err(404, "not-started", "not started");
    return json(200, { ok: true, start: JSON.parse(start).start, owner: await textOf(bucket, `items/${id}/owner`) });
  }
  if (req.method === "GET" && rest.length === 2 && rest[1] === "parts") {
    // after 다음 번호부터(번호 순). 서버는 빠짐없이 넣은 마지막 번호를 after로 준다.
    const after = new URL(req.url).searchParams.get("after");
    if (after !== null && !/^-?\d{1,5}$/.test(after)) return err(400, "bad-seq", "bad after");
    // paused: 기기가 남긴 일시정지 표시(옛 접수에는 없는 필드). 서버는 이를 보고 조각이 없어도 끊김으로 보지 않는다.
    // mic_events: 기기가 주기적으로 남긴 마이크 사건 목록(#552). 서버는 가장 긴 것만 둔다.
    const allowPartial = req.headers.get("X-RealMinute-Partial-Listing") === "1";
    type Step = "part_index" | "pause" | "mic_events";
    const unavailable: Step[] = [];
    const logFailure = (step: Step, status: 200 | 500) => {
      const suppliedId = req.headers.get("X-RealMinute-Request-ID");
      const requestId = suppliedId && /^[0-9a-f]{32}$/.test(suppliedId)
        ? suppliedId : crypto.randomUUID().replaceAll("-", "");
      const ray = req.headers.get("CF-Ray");
      console.error({
        event: "intake_parts_failed", request_id: requestId, step, status,
        timestamp: new Date().toISOString(),
        ...((ray && /^[0-9a-f]{16}-[a-z]{3}$/i.test(ray)) ? { cf_ray: ray } : {}),
      });
      return requestId;
    };
    let step: Step = "part_index";
    const skipUnavailable = (error: unknown) => {
      if (!allowPartial) throw error;
      logFailure(step, 200);
      unavailable.push(step);
    };
    try {
      const listed = await parts(bucket, id, after === null ? -1 : Number(after), true);
      step = "pause";
      const pause = await textOf(bucket, `items/${id}/pause`).catch(skipUnavailable);
      step = "mic_events";
      const mic = await longestMicEvents(bucket, id).catch(skipUnavailable);
      return json(200, { ok: true, parts: listed, ...(pause !== undefined ? { paused: pause === "1" } : {}),
        ...(isRelayResumeId(pause) ? { relay_resume_id: pause } : {}),
        ...(mic !== undefined ? { mic_events: mic } : {}),
        ...(unavailable.length ? { unavailable } : {}) });
    } catch {
      return err(500, "parts-unavailable", "음성 목록을 읽지 못했습니다.", { request_id: logFailure(step, 500) });
    }
  }
  if (req.method === "GET" && rest.length === 2 && rest[1] === "parts-data") {
    // after 다음 번호부터 번호 순으로 최대 max개·약 4 MiB를 묶음 하나로. 서버는 받은 번호로 다음 after를 정한다.
    const q = new URL(req.url).searchParams;
    const after = q.get("after"), maxQ = q.get("max");
    if (after !== null && !/^-?\d{1,5}$/.test(after)) return err(400, "bad-seq", "bad after");
    if (maxQ !== null && !/^\d{1,3}$/.test(maxQ)) return err(400, "bad-max", "bad max");
    const want = Math.min(PULL_BATCH_MAX, Math.max(1, maxQ === null ? PULL_BATCH_DEFAULT : Number(maxQ)));
    const prefix = `items/${id}/p/`;
    const afterSeq = after === null ? -1 : Number(after);
    const picked: { seq: number; size: number }[] = [];
    let total = 0, cursor: string | undefined, full = false;
    do {
      const startAfter = afterSeq >= 0 ? partKey(id, afterSeq) : undefined;
      const page = await bucket.list(cursor ? { prefix, cursor, limit: want } : { prefix, startAfter, limit: want });
      for (const o of page.objects) {
        if (picked.length >= want || (picked.length > 0 && total + o.size > BATCH_MAX_BYTES)) { full = true; break; }
        picked.push({ seq: Number(o.key.slice(prefix.length)), size: o.size });
        total += o.size;
      }
      cursor = !full && picked.length < want && page.truncated ? page.cursor : undefined;
    } while (cursor);
    const objs = await Promise.all(picked.map((p) => bucket.get(partKey(id, p.seq))));
    const present: { seq: number; data: ArrayBuffer }[] = [];
    for (let i = 0; i < picked.length; i++) {
      if (objs[i]) present.push({ seq: picked[i].seq, data: await objs[i]!.arrayBuffer() });
    }
    const size = present.reduce((n, p) => n + 8 + p.data.byteLength, 0);
    const frame = new Uint8Array(size), view = new DataView(frame.buffer);
    let at = 0;
    for (const p of present) {
      view.setUint32(at, p.seq); view.setUint32(at + 4, p.data.byteLength);
      frame.set(new Uint8Array(p.data), at + 8);
      at += 8 + p.data.byteLength;
    }
    return new Response(frame, { headers: { "Content-Type": PARTS_FRAME_TYPE, "X-Parts-Count": String(present.length) } });
  }
  if (req.method === "PUT" && rest.length === 2 && rest[1] === "session") {
    const sid = (await req.text()).trim();
    if (!SESSION_RE.test(sid)) return err(400, "bad-session", "bad session id");
    await bucket.put(`items/${id}/session`, sid);
    await bucket.put(`by-session/${sid}/${id}`, "");
    return json(200, { ok: true });
  }
  if (req.method === "GET" && rest.length === 3 && rest[1] === "parts" && /^\d{1,5}$/.test(rest[2])) {
    const obj = await bucket.get(partKey(id, Number(rest[2])));
    return obj ? new Response(await obj.arrayBuffer(), { headers: { "Content-Type": "application/octet-stream" } })
      : err(404, "no-part", "no such part");
  }
  if (req.method === "DELETE" && rest.length === 1) {
    await markHandedOver(bucket, id);
    return json(200, { ok: true });
  }
  return err(405, "method", "unsupported");
}

// ---------------- 회의 서버가 꺼졌을 때 화면 내보내기 ----------------
// Worker 경로(route)를 화면 주소(/, /meetings, /login, /static/app/…)에만 건다. API(/api/…)는 지금처럼
// 회의 서버로 바로 간다(초 단위로 오가는 녹음 조각이 Worker 요청 수를 쓰지 않게). 서버가 답하면 그 답을
// 그대로 돌려주고(로그인·화면 모두 서버 몫), 답하지 못할 때만 같은 화면을 여기서 내보낸다.
const SHELL_PATHS = new Set(["/", "/meetings", "/login"]);
const STATIC_PREFIX = "/static/app/";
const MEETING_FONT = /^meetings-font-[A-Za-z0-9_-]{8}\.woff2$/;
// 터널이 끊기면 Cloudflare가 530(1033)을, 원본이 응답하지 않으면 502·504·52x를 돌려준다.
const ORIGIN_DOWN = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530]);
const NAV_TIMEOUT_MS = 8000;

const escapeHtml = (text: string) =>
  text.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]!);

export function offlineShell(product: string): string {
  const name = escapeHtml(product);
  return `<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1.0, user-scalable=no"><title>${name}</title>
<link rel="stylesheet" href="${STATIC_PREFIX}meetings-app.css"></head>
<body><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run" data-offline="1" data-product="${name}"></div>
<script type="module" src="${STATIC_PREFIX}meetings-app.js"></script></body></html>`;
}

async function fromOrigin(req: Request, env: Env): Promise<Response | null> {
  const url = new URL(req.url);
  const target = env.ORIGIN ? new Request(env.ORIGIN.replace(/\/+$/, "") + url.pathname + url.search, req) : req;
  try {
    const resp = await fetch(target, (req.method === "GET" || req.method === "HEAD") && !url.pathname.startsWith("/api/")
      ? { signal: AbortSignal.timeout(NAV_TIMEOUT_MS), redirect: "manual" } : { redirect: "manual" });
    return ORIGIN_DOWN.has(resp.status) ? null : resp;
  } catch {
    return null;
  }
}

async function handleShell(req: Request, env: Env, path: string): Promise<Response> {
  const live = await fromOrigin(req, env);
  if (live) return live;
  const assets = env.ASSETS;
  if (path.startsWith(STATIC_PREFIX) && assets && (req.method === "GET" || req.method === "HEAD")) {
    const file = path.slice(STATIC_PREFIX.length);
    if (file === "meetings-app.js" || file === "meetings-app.css" || MEETING_FONT.test(file)) {
      const resp = await assets.fetch(new Request(new URL(`/${file}`, req.url), { method: req.method }));
      if (resp.ok) return new Response(resp.body, { headers: { "Content-Type": resp.headers.get("Content-Type") || "", "Cache-Control": "no-store" } });
    }
  }
  if (SHELL_PATHS.has(path) && assets && req.method === "GET") {
    return new Response(offlineShell(env.PRODUCT_NAME || "RealMinute"), {
      headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
    });
  }
  return new Response("서버에 연결되지 않습니다. 잠시 뒤 다시 시도하세요.", {
    status: 503, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", "Retry-After": "30" },
  });
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    const path = new URL(req.url).pathname;
    if (SHELL_PATHS.has(path) || path.startsWith(STATIC_PREFIX)) return handleShell(req, env, path);
    const corsHeaders = cors(req, env);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: corsHeaders });
    const segs = path.split("/").filter(Boolean);
    if (segs[0] !== "intake") {
      // 경로를 주소 전체에 걸었을 때: 나머지(API 등)는 회의 서버로 넘긴다. 서버가 꺼져 있으면 503 —
      // 화면은 이를 「연결 문제」로 보고 기기에 보관한 채 다시 보낸다(404면 거절로 보고 작업을 버린다).
      return (await fromOrigin(req, env)) ?? err(503, "origin-down", "서버에 연결되지 않습니다.");
    }
    if (segs[1] !== "v1") return err(404, "not-found", "not found");
    let resp: Response;
    if (segs[2] === "items" && segs[3] && ID_RE.test(segs[3])) resp = await handleItem(req, env, segs[3], segs.slice(4));
    else if (segs[2] === "pull") return handlePull(req, env, segs.slice(3));
    else resp = err(404, "not-found", "not found");
    for (const [k, v] of Object.entries(corsHeaders)) resp.headers.set(k, v);
    return resp;
  },
};
