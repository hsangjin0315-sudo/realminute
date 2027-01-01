import { serverDown } from "./live.ts";
import { pageFetch, writeFetch } from "./csrf.ts";
// 동일출처 /api/meetings/* 호출.
// 옛 화면의 postJSON/getJSON과 같은 계약으로, 실패하면 Error에 status·data를 붙여 던진다.
export class ApiError extends Error {
  status: number;
  data: Record<string, any>;
  constructor(message: string, status: number, data: Record<string, any>) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

const XHR = { "X-Requested-With": "XMLHttpRequest" };

/** 회의 서버(PC)에 닿지 않을 때 실패 문구. 띠(ServerNotice)와 같은 말을 한다. */
export const SERVER_DOWN_MESSAGE =
  "서버에 연결되지 않아 지금은 할 수 없습니다. 지금은 녹음과 파일 올리기만 됩니다.";

async function parse(resp: Response): Promise<Record<string, any>> {
  try {
    return await resp.json();
  } catch {
    return {};
  }
}

type WriteOptions = { headers?: Record<string, string>; keepalive?: boolean; signal?: AbortSignal };

async function sendJSON<T>(method: "POST" | "PATCH", url: string, payload: unknown, options: WriteOptions): Promise<T> {
  const resp = await writeFetch(url, {
    method,
    headers: { "Content-Type": "application/json", ...XHR, ...options.headers },
    body: JSON.stringify(payload),
    ...(options.keepalive ? { keepalive: true } : {}),
    ...(options.signal ? { signal: options.signal } : {}),
  });
  const data = await parse(resp);
  if (!resp.ok || !data.ok) throw new ApiError(data.error ?? "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.", resp.status, data);
  return data as T;
}

export async function postJSON<T = Record<string, any>>(url: string, payload: unknown, options: WriteOptions = {}): Promise<T> {
  return sendJSON<T>("POST", url, payload, options);
}

export async function patchJSON<T = Record<string, any>>(url: string, payload: unknown): Promise<T> {
  return sendJSON<T>("PATCH", url, payload, {});
}

export async function getJSON<T = Record<string, any>>(url: string, signal?: AbortSignal, isCurrent?: () => boolean): Promise<T> {
  const resp = await pageFetch(url, { headers: { Accept: "application/json" }, ...(signal ? { signal } : {}) }, isCurrent);
  const data = await parse(resp);
  if (!resp.ok || data.ok === false) throw new ApiError(data.error ?? "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.", resp.status, data);
  return data as T;
}

/** 파일·음성 조각처럼 원문 바이트를 보내는 요청. fallback은 서버가 사유를 안 줄 때의 문구 접두어. */
export async function postBinary<T = Record<string, any>>(
  url: string, body: Blob, fallback: string, signal?: AbortSignal,
): Promise<T> {
  const resp = await writeFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream", ...XHR },
    body,
    signal,
  });
  const data = await parse(resp);
  if (!resp.ok || !data.ok) throw new ApiError(data.error ?? `${fallback} (${resp.status})`, resp.status, data);
  return data as T;
}

export async function deleteJSON<T = Record<string, any>>(url: string, payload: unknown, fallback: string): Promise<T> {
  const resp = await writeFetch(url, {
    method: "DELETE",
    headers: { "Content-Type": "application/json", ...XHR },
    body: JSON.stringify(payload),
  });
  const data = await parse(resp);
  if (!resp.ok || !data.ok) throw new ApiError(data.error ?? `${fallback} (${resp.status})`, resp.status, data);
  return data as T;
}

export const q = (params: Record<string, string | number | boolean | null | undefined>) => {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") sp.set(k, String(v));
  return sp.toString();
};

/** 사람에게 보이는 한 줄 실패 문구. 서버가 준 사유(data.error)만 그대로 쓰고,
 *  나머지는 원문을 console.warn에 남기고 쉬운 한국어로 바꾼다. */
export const errMsg = (err: unknown) => {
  if (serverDown() && (!(err instanceof ApiError) || err.status === 0 || err.status >= 500)) {
    console.warn(err instanceof Error ? err.message : String(err));
    return SERVER_DOWN_MESSAGE;
  }
  if (err instanceof ApiError) {
    if (typeof err.data?.error === "string" && err.data.error) return err.message;
    if (err.status === 401) {
      console.warn(err.message);
      return "로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다.";
    }
    if (err.status === 0 || err.status >= 500) {
      console.warn(err.message);
      return "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.";
    }
    return err.message;
  }
  const raw = err instanceof Error ? err.message : String(err);
  const name = (err as Error)?.name;
  if (name === "AbortError" || name === "TimeoutError") {
    console.warn(raw);
    return "응답이 너무 오래 걸려 멈췄습니다. 잠시 뒤 다시 시도하세요.";
  }
  const offline = typeof navigator !== "undefined" && (navigator as Navigator).onLine === false;
  if (err instanceof TypeError || offline) {
    console.warn(raw);
    return "인터넷 연결이 끊겼습니다. 연결을 확인한 뒤 다시 시도하세요.";
  }
  console.warn(raw);
  return "알 수 없는 문제가 생겼습니다. 다시 시도하세요.";
};

/** 연결·서버 쪽 일시 문제(오프라인·끊김·시간 초과·중개/서버 오류)면 true.
 *  입력이 틀린 게 아니므로 기다렸다 같은 요청을 다시 보낸다. 4xx 거절은 false — 사유를 보인다.
 *  로그인 만료(401)는 true지만 연결 문제와 다르게 다룬다: 다시 로그인하라는 안내를 보인다. */
export function retryable(err: unknown): boolean {
  if (err instanceof ApiError) {
    const s = err.status;
    return s === 0 || s === 401 || s === 408 || s === 429 || s >= 500;
  }
  return err instanceof TypeError || ["AbortError", "TimeoutError"].includes((err as Error)?.name);
}

/** 휴지통으로 옮겨진 회의에 닿아 서버가 404/410으로 거절 — 일시 오류가 아니므로 재시도하지 않는다. */
export function isGoneError(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.status === 410);
}

/** The saved copy belongs to a new incarnation after another viewer restored it. */
export function isNoteRevisionError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 412 && err.data.block === "note-revision";
}

/** 연결이 돌아왔을 법한 때(온라인 전환·화면 복귀)나 ms가 지나면 풀린다. */
export function waitForRetry(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const doc = typeof document !== "undefined" ? document : undefined;
    const win = typeof window !== "undefined" && typeof window.setTimeout === "function" ? window : undefined;
    const vis = () => { if (!doc || !doc.hidden) done(); };
    let timer: unknown;
    const done = () => {
      if (timer !== undefined) {
        if (win && typeof win.clearTimeout === "function") win.clearTimeout(timer as number);
        else clearTimeout(timer as ReturnType<typeof globalThis.setTimeout>);
      }
      win?.removeEventListener("online", done);
      doc?.removeEventListener("visibilitychange", vis);
      resolve();
    };
    timer = win ? win.setTimeout(done, ms) : setTimeout(done, ms);
    win?.addEventListener("online", done);
    doc?.addEventListener("visibilitychange", vis);
  });
}

/** 보낼 수 있을 때까지 조용히 다시 보낸다. 일시 문제마다 onWait(err), 기다린 뒤 성공하면 onWait(null).
 *  거절(retryable이 false)은 그대로 던진다. */
export async function untilSent<T>(fn: () => Promise<T>, onWait: (err: unknown) => void): Promise<T> {
  for (let delay = 1000, waited = false; ; delay = Math.min(delay * 2, 30000)) {
    try {
      const out = await fn();
      if (waited) onWait(null);
      return out;
    } catch (err: unknown) {
      if (!retryable(err)) throw err;
      waited = true;
      onWait(err);
      await waitForRetry(delay);
    }
  }
}
