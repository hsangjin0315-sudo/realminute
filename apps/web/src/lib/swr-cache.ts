// "저장해 둔 것을 먼저 보여 주고 뒤에서 새로 읽는" 캐시의 순수 부분.
// 저장소(localStorage)는 인자로 받아 시험할 수 있고, 모든 접근은 try/catch로 감싼다(사생활 보호 모드 등).
// 저장해 둔 값은 화면을 빨리 채우는 용도일 뿐, 어떤 동작의 근거로도 쓰지 않는다.

export interface StorageLike {
  readonly length: number;
  key(index: number): string | null;
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export const LIST_CACHE_PREFIX = "rm-past-list-v1";
/** 저장 상한(문자 수 기준 근사). 넘으면 저장하지 않는다. */
export const LIST_CACHE_MAX_BYTES = 300 * 1024;
/** 저장해 둔 목록을 보여 주는 최대 기간. 이보다 오래되면 버린다. */
export const LIST_CACHE_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
/** 필터 조합별로 남기는 최대 개수. 넘으면 오래된 것부터 지운다. */
export const LIST_CACHE_MAX_ENTRIES = 8;

/** 필터 값을 키 순서와 무관한 한 문자열로 만든다. */
export function filterSignature(filters: Record<string, unknown>): string {
  return JSON.stringify(
    Object.keys(filters).sort().map((k) => [k, filters[k] ?? ""]),
  );
}

export function listCachePrefix(user: string): string {
  return `${LIST_CACHE_PREFIX}:${encodeURIComponent(user.trim().toLowerCase() || "-")}:`;
}

export function listCacheKey(user: string, filters: Record<string, unknown>): string {
  return listCachePrefix(user) + encodeURIComponent(filterSignature(filters));
}

export interface ListEntry<T> {
  rows: T[];
  total: number;
  savedAt: number;
}

interface Stored<T> extends ListEntry<T> {
  key: string;
}

function byteSize(s: string): number {
  // UTF-16이라 저장소 실사용량은 문자 수의 2배에 가깝다. 보수적으로 2배로 센다.
  return s.length * 2;
}

/** 첫 쪽 결과를 저장한다. 상한을 넘거나 저장소가 막혀 있으면 false. */
export function saveList<T>(
  storage: StorageLike | null,
  key: string,
  rows: T[],
  total: number,
  now: number,
  maxBytes = LIST_CACHE_MAX_BYTES,
): boolean {
  if (!storage) return false;
  try {
    const payload: Stored<T> = { key, rows, total, savedAt: now };
    const text = JSON.stringify(payload);
    if (byteSize(text) > maxBytes) {
      storage.removeItem(key); // 커진 목록이 옛 저장본을 남겨 두지 않게 한다.
      return false;
    }
    storage.setItem(key, text);
    pruneLists(storage, key);
    return true;
  } catch {
    return false;
  }
}

/** 저장해 둔 첫 쪽을 읽는다. 없거나 낡았거나 망가졌거나 다른 키의 것이면 null. */
export function loadList<T>(
  storage: StorageLike | null,
  key: string,
  now: number,
  maxAgeMs = LIST_CACHE_MAX_AGE_MS,
): ListEntry<T> | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(key);
    if (!raw) return null;
    const v = JSON.parse(raw) as Partial<Stored<T>> | null;
    if (!v || v.key !== key || !Array.isArray(v.rows) || typeof v.total !== "number" || typeof v.savedAt !== "number") {
      storage.removeItem(key);
      return null;
    }
    const age = now - v.savedAt;
    if (age < 0 || age > maxAgeMs) {
      storage.removeItem(key);
      return null;
    }
    return { rows: v.rows, total: v.total, savedAt: v.savedAt };
  } catch {
    return null;
  }
}

/** 목록 캐시 키가 maxEntries개를 넘으면 오래된 것부터 지운다(방금 쓴 keep은 남긴다). */
export function pruneLists(storage: StorageLike, keep: string, maxEntries = LIST_CACHE_MAX_ENTRIES): void {
  try {
    const found: { key: string; at: number }[] = [];
    for (let i = 0; i < storage.length; i++) {
      const k = storage.key(i);
      if (!k || !k.startsWith(`${LIST_CACHE_PREFIX}:`)) continue;
      let at = 0;
      try {
        at = (JSON.parse(storage.getItem(k) ?? "{}") as { savedAt?: number }).savedAt ?? 0;
      } catch { /* 망가진 항목은 가장 오래된 것으로 친다 */ }
      found.push({ key: k, at });
    }
    if (found.length <= maxEntries) return;
    found.sort((a, b) => a.at - b.at);
    for (const f of found.slice(0, found.length - maxEntries)) {
      if (f.key !== keep) storage.removeItem(f.key);
    }
  } catch { /* 무시 */ }
}

/** 메모리 캐시: 유효기간(TTL)과 최대 개수. 넘치면 가장 오래 안 쓴 것부터 버린다. */
export class TtlCache<T> {
  private map = new Map<string, { value: T; at: number }>();
  private readonly ttlMs: number;
  private readonly maxEntries: number;
  private readonly now: () => number;
  constructor(ttlMs: number, maxEntries: number, now: () => number = Date.now) {
    this.ttlMs = ttlMs;
    this.maxEntries = maxEntries;
    this.now = now;
  }

  get(key: string): T | undefined {
    const e = this.map.get(key);
    if (!e) return undefined;
    if (this.now() - e.at > this.ttlMs) {
      this.map.delete(key);
      return undefined;
    }
    // 최근 사용으로 갱신(Map 순서 끝으로).
    this.map.delete(key);
    this.map.set(key, e);
    return e.value;
  }

  set(key: string, value: T): void {
    this.map.delete(key);
    this.map.set(key, { value, at: this.now() });
    while (this.map.size > this.maxEntries) {
      const oldest = this.map.keys().next().value as string;
      this.map.delete(oldest);
    }
  }

  delete(key: string): void {
    this.map.delete(key);
  }

  /** 꺼내면서 지운다(한 번만 쓰는 선읽기용). */
  take(key: string): T | undefined {
    const v = this.get(key);
    this.map.delete(key);
    return v;
  }

  get size(): number {
    return this.map.size;
  }
}

/** 동시에 돌리는 작업 수를 제한한다. 대기열이 maxQueue를 넘으면 가장 오래 기다린 것을 버린다. */
export class Limiter {
  private running = 0;
  private queue: (() => Promise<unknown>)[] = [];
  private readonly maxRunning: number;
  private readonly maxQueue: number;
  constructor(maxRunning = 2, maxQueue = 6) {
    this.maxRunning = maxRunning;
    this.maxQueue = maxQueue;
  }

  /** 작업을 예약한다. 실패는 삼킨다(선읽기는 실패해도 아무 일도 없어야 한다). */
  schedule(task: () => Promise<unknown>): void {
    this.queue.push(task);
    while (this.queue.length > this.maxQueue) this.queue.shift();
    this.pump();
  }

  private pump(): void {
    while (this.running < this.maxRunning && this.queue.length) {
      const task = this.queue.shift()!;
      this.running++;
      Promise.resolve()
        .then(task)
        .catch(() => undefined)
        .finally(() => {
          this.running--;
          this.pump();
        });
    }
  }

  get active(): number {
    return this.running;
  }
}
