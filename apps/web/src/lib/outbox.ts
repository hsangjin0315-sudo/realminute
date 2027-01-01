import { pageAccountConfirmed } from "./csrf.ts";
import { jobsNeedOwner, offlineScreen, pageUser, recordingPrincipal } from "./offline-shell.ts";

export interface AuthorChoice { choice: string; sends_to: string[]; excerpts?: true; excerpts_for?: string }
export type FinishDecision =
  | { kind: "save" }
  | { kind: "short"; press?: AuthorChoice }
  | { kind: "make"; press?: AuthorChoice };
export interface OutChunk { sid: string; seq: number; blob: Blob; capturedBefore?: string }
export interface OutAttachment { id: string; name: string; blob: Blob; attachmentId: string }
export interface OutJob {
  key: string;
  origin: "recording" | "upload";
  /** 파일은 올리기가 끝나야 생긴다. */
  sid: string | null;
  step: "recording" | "chunks" | "upload" | "stop" | "transcribe" | "discard" | "kept";
  /** 녹음 조각 생성 수와 마지막 조각 시점의 녹음 경과(초). */
  produced: number;
  elapsedSec: number;
  /** /stop 본문 중 입력 부분(공유 대상·참석자·메모). 마침 순간의 값으로 고정한다. */
  stopBody: Record<string, unknown>;
  unsentNote?: Record<string, unknown>;
  forceShort: boolean;
  extraPaths: string[];
  /** 파일 올리기 원본과 쿼리(올리기 키 포함 — 다시 보내도 서버가 같은 회의로 회수한다). */
  file?: Blob;
  uploadQuery?: string;
  /** 회의 서버에 닿지 않아 클라우드 접수로 돌린 파일의 접수 번호(다시 열면 남은 조각부터 보낸다). */
  intakeId?: string;
  /** 클라우드 녹음의 시작 정보(있으면 클라우드 녹음이다. key가 접수 번호, sid는 서버가 연 세션을 알게 되면 채운다). */
  cloudStart?: Record<string, unknown>;
  startedWithoutKey?: boolean;
  /** Sealed originals stay local until handoff; reload must not resend them to a sealed item. */
  cloudSealed?: boolean;
  cloudAfter?: "transcribe" | "stop" | "discard" | "client";
  /** A backup recording of this meeting (#314): no memo, no minutes; the meeting keeps both. */
  backupOf?: string;
  native?: {
    prepared: string | null;
    unpressed?: boolean;
  };
  deviceStart?: Record<string, unknown>;
  devicePrincipal?: string;
  pageAccount?: string;
  account?: string;
  claimDeclined?: boolean;
  unfinishedIntakeSid?: string;
  deviceVerified?: boolean;
  remoteFinishAt?: string;
  remoteFinishHeld?: boolean;
  /** 클라우드 녹음: 만든 조각의 바이트 합(봉인 때 쓴다). */
  bytes?: number;
  attachments: OutAttachment[];
  /** 중지 없이 창이 닫힌 녹음(다시 열 때 확인을 묻는다). */
  interrupted?: boolean;
  cancelRefused?: boolean;
  /** 일시정지 중이었다(창이 닫힌 뒤에도 남는다). 다시 열면 중단된 녹음처럼 마치고, 클라우드에 남긴 정지 표시는 마치기 전에 지운다. */
  paused?: boolean;
  /** 보내다 실패한 조각 번호(마침에 실어 서버가 빠진 구간·원인을 기록한다, #217). */
  sendFailures?: number[];
  /** 녹음 중 네트워크가 끊겼다는 기기 보고(마침 device_offline 근거). */
  hadOffline?: boolean;
  /** 전사 요청을 한 번이라도 보냈는지(응답을 못 받았으면 다시 보내기 전에 서버에 묻는다). */
  transcribeTried?: boolean;
  finishDecision?: FinishDecision;
  noteKey?: "meeting" | "local";
  handedCarried?: boolean;
  audioDamaged?: string;
  pendingRecoveryStop?: { sourceSid: string; recoverySid: string };
  keepDeviceParts?: boolean;
  submissionHeld?: boolean;
  updatedAt: number;
}

const TEMPORARY = "temp:";
export const temporaryPrincipal = (typed: string) => TEMPORARY + typed;
export const temporaryId = (j: Pick<OutJob, "devicePrincipal">): string | null =>
  j.devicePrincipal?.startsWith(TEMPORARY) ? j.devicePrincipal.slice(TEMPORARY.length) : null;

const accountOf = (j: OutJob) => j.devicePrincipal ?? j.account;

async function storedJobs(key?: string): Promise<{ own: OutJob[]; others: OutJob[] }> {
  const all = (await run<OutJob[]>("jobs", "readonly", (s) => s.getAll(key))) ?? [];
  const requiresOwner = jobsNeedOwner();
  const offline = offlineScreen();
  const user = offline ? "" : pageUser();
  const me = all.some((j) => (offline || !j.pageAccount) && accountOf(j)) ? await recordingPrincipal() : null;
  const confirmedUser = user && all.some((j) => j.pageAccount === user) && await pageAccountConfirmed()
    ? user : "";
  const mine = (j: OutJob) => {
    if (j.pageAccount && !offline) return j.pageAccount === confirmedUser;
    const account = accountOf(j);
    return account ? account === me : !requiresOwner && !j.pageAccount;
  };
  return { own: all.filter(mine), others: all.filter((j) => !mine(j)) };
}

export type JobUpdate = { kind: "updated"; job: OutJob } | { kind: "missing" } | { kind: "inactive" } | { kind: "failed" };
type JobChange = (latest: OutJob) => void | false;

let dbp: Promise<IDBDatabase | null> | null = null;

function db(): Promise<IDBDatabase | null> {
  if (dbp) return dbp;
  const opening = new Promise<IDBDatabase | null>((resolve) => {
    let abandoned = false;
    const fail = () => {
      abandoned = true;
      resolve(null);
    };
    try {
      const req = indexedDB.open("enp-minute-outbox", 1);
      req.onupgradeneeded = () => {
        if (abandoned) return req.transaction?.abort();
        req.result.createObjectStore("chunks", { keyPath: ["sid", "seq"] });
        req.result.createObjectStore("jobs", { keyPath: "key" });
      };
      req.onsuccess = () => {
        const connection = req.result;
        if (abandoned) return connection.close();
        connection.onclose = connection.onversionchange = () => {
          if (dbp === opening) dbp = null;
          connection.close();
        };
        resolve(connection);
      };
      req.onerror = req.onblocked = fail;
    } catch {
      fail();
    }
  });
  dbp = opening;
  void opening.then(connection => {
    if (!connection && dbp === opening) dbp = null;
  });
  return opening;
}

function run<T>(store: "chunks" | "jobs", mode: IDBTransactionMode,
  fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T | undefined> {
  return db().then((d) => new Promise<T | undefined>((resolve) => {
    if (!d) return resolve(undefined);
    try {
      const tx = d.transaction(store, mode);
      const req = fn(tx.objectStore(store));
      tx.oncomplete = () => resolve(req.result);
      tx.onerror = tx.onabort = () => resolve(undefined);
    } catch {
      resolve(undefined);
    }
  }));
}

const ofSession = (sid: string) => IDBKeyRange.bound([sid, 0], [sid, Infinity]);

async function jobAt(key: string, change?: JobChange): Promise<JobUpdate> {
  let inactive = false;
  const rows = await run<OutJob[]>("jobs", change ? "readwrite" : "readonly", (store) => {
    const request = store.getAll(key, 1);
    if (change) request.onsuccess = () => {
      const [latest] = request.result;
      if (!latest) return;
      try {
        if (change(latest) === false) {
          inactive = true;
          return;
        }
        latest.updatedAt = Date.now();
        store.put(latest);
      } catch {
        store.transaction.abort();
      }
    };
    return request;
  });
  if (!rows) return { kind: "failed" };
  if (inactive) return { kind: "inactive" };
  return rows.length ? { kind: "updated", job: rows[0] } : { kind: "missing" };
}

export const outbox = {
  ok: async () => (await db()) !== null,
  waiting: async (): Promise<"some" | "none" | "unreadable"> => {
    const [jobs, chunks] = await Promise.all((["jobs", "chunks"] as const).map((name) => run(name, "readonly", (s) => s.count())));
    if (jobs === undefined || chunks === undefined) return "unreadable";
    return jobs + chunks > 0 ? "some" : "none";
  },
  putChunk: (c: OutChunk) => run("chunks", "readwrite", (s) => s.put(c)),
  putRecordingChunk: async (c: OutChunk, j: OutJob): Promise<boolean> => {
    const snapshot = { ...j, updatedAt: Date.now() };
    const d = await db();
    if (!d) return false;
    return new Promise((resolve) => {
      try {
        const tx = d.transaction(["jobs", "chunks"], "readwrite");
        tx.oncomplete = () => resolve(true);
        tx.onerror = tx.onabort = () => resolve(false);
        try {
          tx.objectStore("jobs").put(snapshot);
          tx.objectStore("chunks").put(c);
        } catch {
          tx.abort();
        }
      } catch {
        resolve(false);
      }
    });
  },
  clearRecording: async (
    key: string, disposition: "remove-job" | "keep-submission" = "remove-job",
    guard?: (job: OutJob) => boolean, chunkSid = key,
  ): Promise<boolean> => {
    const d = await db();
    if (!d) return false;
    return new Promise((resolve) => {
      try {
        const tx = d.transaction(["jobs", "chunks"], "readwrite");
        tx.oncomplete = () => resolve(true);
        tx.onerror = tx.onabort = () => resolve(false);
        try {
          const jobs = tx.objectStore("jobs");
          tx.objectStore("chunks").delete(ofSession(chunkSid));
          if (disposition === "remove-job" && !guard) {
            jobs.delete(key);
          } else {
            const request = jobs.get(key);
            request.onsuccess = () => {
              try {
                const latest: OutJob | undefined = request.result;
                if (guard && (!latest || !guard(latest))) return tx.abort();
                if (disposition === "keep-submission" && latest?.submissionHeld) {
                  delete latest.audioDamaged;
                  delete latest.pendingRecoveryStop;
                  jobs.put({ ...latest, deviceVerified: true, updatedAt: Date.now() });
                } else {
                  jobs.delete(key);
                }
              } catch {
                tx.abort();
              }
            };
          }
        } catch {
          tx.abort();
        }
      } catch {
        resolve(false);
      }
    });
  },
  delChunk: (sid: string, seq: number) => run("chunks", "readwrite", (s) => s.delete([sid, seq])),
  delChunks: (sid: string) => run("chunks", "readwrite", (s) => s.delete(ofSession(sid))),
  chunks: async (sid: string) => (await run<OutChunk[]>("chunks", "readonly", (s) => s.getAll(ofSession(sid)))) ?? [],
  /** Undefined means storage could not be read; it is not proof of absent audio. */
  chunkInventory: (sid: string) => run<OutChunk[]>("chunks", "readonly", (s) => s.getAll(ofSession(sid))),
  putJob: async (j: OutJob, guard?: (latest: OutJob | undefined, next: OutJob) => boolean) => {
    const next = { ...j, updatedAt: Date.now() };
    if (!guard) return run("jobs", "readwrite", s => s.put(next));
    const saved = await run<OutJob[]>("jobs", "readwrite", store => {
      const request = store.getAll(next.key, 1);
      request.onsuccess = () => {
        try {
          if (!guard(request.result[0], next)) return store.transaction.abort();
          store.put(next);
        } catch {
          store.transaction.abort();
        }
      };
      return request;
    });
    return saved ? next.key : undefined;
  },
  readJob: (key: string) => jobAt(key),
  updateJob: (key: string, change: JobChange) => jobAt(key, change),
  delJob: (key: string) => run("jobs", "readwrite", (s) => s.delete(key)),
  empty: async () => {
    const count = await run<number>("jobs", "readonly", (s) => s.count());
    return count === undefined ? undefined : count === 0;
  },
  jobs: async (key?: string) => (await storedJobs(key)).own,
  others: async () => (await storedJobs()).others,
};
