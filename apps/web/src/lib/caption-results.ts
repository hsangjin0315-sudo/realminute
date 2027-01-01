import { pageFetch, writeFetch } from "./csrf.ts";
import type { CaptionEmptyReason, CaptionInputEvent, CaptionRun, CaptionUnavailable, RunId, SessionId } from "./caption-input.ts";

type Cursor = number & { readonly __brand: "CaptionCursor" };
type SegmentId = number & { readonly __brand: "CaptionSegmentId" };
type SegmentRevision = number & { readonly __brand: "CaptionSegmentRevision" };

export type TranslationStatus = "pending" | "translated" | "unavailable";
export type LineTranslation = Readonly<{ status: TranslationStatus; text: string | null; reason: string | null }>;
export type TranslationRunStatus = "off" | "active" | "degraded" | "halted";
export type TranslationState = Readonly<{ status: TranslationRunStatus; targetLanguage: string | null; reason: string | null }>;
export type CaptionLine = Readonly<{ id: number; revision: number; text: string; translation?: LineTranslation }>;
type CaptionText = Readonly<{ finals: readonly CaptionLine[]; partial: CaptionLine | null; inputGaps: number; translation?: TranslationState }>;
type Retrying = { kind: "retrying"; finals: readonly CaptionLine[] };
export type ViewerCaption = ({ kind: "live" } & CaptionText) | Retrying;
export type CaptionView =
  | { kind: "hidden" }
  | { kind: "waiting" | "tap"; sid: SessionId }
  | { kind: "paused"; sid: SessionId; finals: readonly CaptionLine[] }
  | (Retrying & { sid: SessionId; run: RunId | null })
  | { kind: "failed"; sid: SessionId; reason: CaptionUnavailable }
  | ({ kind: "live"; sid: SessionId; run: RunId; resynced: boolean } & CaptionText);

type ParsedSegment = Readonly<{
  id: SegmentId; revision: SegmentRevision; kind: "partial" | "final"; text: string;
  firstSeq: number; lastSeq: number; startSample: number; endSample: number;
  translation?: LineTranslation;
}>;
export type ParsedSnapshot = Readonly<{
  sid: SessionId; run: RunId; sampleRate: number; cursor: Cursor; reset: boolean;
  evictedThrough: Cursor; gaps: number; failed: boolean; failReason: string | null;
  finals: readonly ParsedSegment[]; partial: ParsedSegment | null;
  translation?: TranslationState;
}>;

const CURSOR_MAX = 2 ** 53 - 1;
const OFFSET_MAX = 2147483647;
const SEQ_MAX = 1000000;
const TEXT_MAX = 2048;
const TOTAL_MAX = 8192;
const RESPONSE_MAX = 64 * 1024;
const REQUEST_TIMEOUT_MS = 2400;
const POLL_MS = 500;
const RETRY_MS = [1000, 2000, 4000];
const RETRY_MAX = 3;
const RETRY_AFTER_MAX_MS = 4000;
const RUN_RE = /^[0-9a-f]{32}$/;
const VIEWER_REVISION_RE = /^(?:none|[0-9a-f]{32})$/;
const FAIL_REASONS = ["input-pressure", "provider-timeout", "provider-failed", "invalid-result", "result-limit", "budget-exhausted", "unsupported-language"];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isSafeInt(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
}

function isCursor(value: unknown): value is Cursor {
  return isSafeInt(value, 0, CURSOR_MAX);
}

function isSegmentId(value: unknown): value is SegmentId {
  return isSafeInt(value, 1, CURSOR_MAX);
}

function isSegmentRevision(value: unknown): value is SegmentRevision {
  return isSafeInt(value, 1, CURSOR_MAX);
}

function isMatchingSessionId(value: unknown, expected: SessionId): value is SessionId {
  return typeof value === "string" && value.length > 0 && value === expected;
}

function isMatchingRunId(value: unknown, expected: RunId): value is RunId {
  return typeof value === "string" && RUN_RE.test(value) && value === expected;
}

function codepoints(text: string): number {
  return Array.from(text).length;
}

function validText(text: unknown): text is string {
  if (typeof text !== "string") return false;
  if (!text || !text.trim()) return false;
  if (codepoints(text) > TEXT_MAX) return false;
  for (const char of text) {
    const code = char.codePointAt(0) ?? 0;
    if (code < 32 && char !== "\t" && char !== "\n") return false;
    if (code === 127) return false;
  }
  return true;
}

function parseLineTranslation(raw: unknown): LineTranslation | undefined {
  if (raw === undefined) return undefined;
  if (!isRecord(raw)) return undefined;
  const status = raw.status;
  const text = raw.text;
  const reason = raw.reason;
  if (status !== "pending" && status !== "translated" && status !== "unavailable") return undefined;
  if (text !== null && !validText(text)) return undefined;
  if (reason !== null && typeof reason !== "string") return undefined;
  return { status, text, reason };
}

function parseTranslationState(raw: unknown): TranslationState | undefined {
  if (raw === undefined) return undefined;
  if (!isRecord(raw)) return undefined;
  const status = raw.status;
  const target = raw.target_language;
  const reason = raw.reason;
  if (status !== "off" && status !== "active" && status !== "degraded" && status !== "halted") return undefined;
  if (target !== null && typeof target !== "string") return undefined;
  if (reason !== null && typeof reason !== "string") return undefined;
  return { status, targetLanguage: target, reason };
}

function parseSegment(value: unknown): ParsedSegment | null {
  if (!isRecord(value)) return null;
  const id = value.id;
  const revision = value.revision;
  const kind = value.kind;
  const text = value.text;
  const firstSeq = value.first_seq;
  const lastSeq = value.last_seq;
  const startSample = value.start_sample;
  const endSample = value.end_sample;
  if (!isSegmentId(id)) return null;
  if (!isSegmentRevision(revision)) return null;
  if (kind !== "partial" && kind !== "final") return null;
  if (!validText(text)) return null;
  if (!isSafeInt(firstSeq, 0, SEQ_MAX)) return null;
  if (!isSafeInt(lastSeq, 0, SEQ_MAX)) return null;
  if (firstSeq > lastSeq) return null;
  if (!isSafeInt(startSample, 0, OFFSET_MAX)) return null;
  if (!isSafeInt(endSample, 0, OFFSET_MAX)) return null;
  if (startSample >= endSample) return null;
  const translation = parseLineTranslation(value.translation);
  if (translation === undefined) return { id, revision, kind, text, firstSeq, lastSeq, startSample, endSample };
  return { id, revision, kind, text, firstSeq, lastSeq, startSample, endSample, translation };
}

export function parseSnapshot(value: unknown, expected: CaptionRun): { kind: "accepted"; value: ParsedSnapshot } | { kind: "invalid" } {
  if (!isRecord(value)) return { kind: "invalid" };
  if (value.ok !== true) return { kind: "invalid" };
  const snapshot = value.snapshot;
  if (!isRecord(snapshot)) return { kind: "invalid" };
  const sid = snapshot.session_id;
  const run = snapshot.run;
  const sampleRate = snapshot.sample_rate;
  const cursor = snapshot.cursor;
  const reset = snapshot.reset;
  const evictedThrough = snapshot.evicted_through;
  const state = snapshot.state;
  const finals = snapshot.finals;
  const partial = snapshot.partial;
  if (!isMatchingSessionId(sid, expected.sid)) return { kind: "invalid" };
  if (!isMatchingRunId(run, expected.run)) return { kind: "invalid" };
  if (!isSafeInt(sampleRate, 8000, 96000) || sampleRate !== expected.sampleRate) return { kind: "invalid" };
  if (!isCursor(cursor)) return { kind: "invalid" };
  if (typeof reset !== "boolean") return { kind: "invalid" };
  if (!isCursor(evictedThrough)) return { kind: "invalid" };
  if (evictedThrough > cursor) return { kind: "invalid" };
  if (!isRecord(state)) return { kind: "invalid" };
  const status = state.status;
  const inputGaps = state.input_gaps;
  if (status !== "active" && status !== "failed") return { kind: "invalid" };
  if (!isSafeInt(inputGaps, 0, CURSOR_MAX)) return { kind: "invalid" };
  let failReason: string | null = null;
  if (status === "failed") {
    const reason = state.reason;
    if (typeof reason !== "string" || !FAIL_REASONS.includes(reason)) return { kind: "invalid" };
    failReason = reason;
  }
  if (!Array.isArray(finals) || finals.length > 3) return { kind: "invalid" };
  const parsedFinals: ParsedSegment[] = [];
  for (const entry of finals) {
    const segment = parseSegment(entry);
    if (!segment || segment.kind !== "final") return { kind: "invalid" };
    parsedFinals.push(segment);
  }
  for (let i = 1; i < parsedFinals.length; i++) {
    if (parsedFinals[i].id <= parsedFinals[i - 1].id) return { kind: "invalid" };
  }
  let parsedPartial: ParsedSegment | null = null;
  if (partial !== null) {
    const segment = parseSegment(partial);
    if (!segment || segment.kind !== "partial") return { kind: "invalid" };
    parsedPartial = segment;
  }
  if (parsedPartial && parsedFinals.length > 0) {
    if (parsedPartial.id <= parsedFinals[parsedFinals.length - 1].id) return { kind: "invalid" };
  }
  let total = 0;
  for (const segment of parsedFinals) total += codepoints(segment.text);
  if (parsedPartial) total += codepoints(parsedPartial.text);
  if (total > TOTAL_MAX) return { kind: "invalid" };
  const translation = parseTranslationState(snapshot.translation);
  return {
    kind: "accepted",
    value: translation === undefined ? {
      sid, run, sampleRate, cursor, reset, evictedThrough,
      gaps: inputGaps, failed: status === "failed", failReason,
      finals: parsedFinals, partial: parsedPartial,
    } : {
      sid, run, sampleRate, cursor, reset, evictedThrough,
      gaps: inputGaps, failed: status === "failed", failReason,
      finals: parsedFinals, partial: parsedPartial, translation,
    },
  };
}

function toLine(segment: ParsedSegment): CaptionLine {
  if (segment.translation === undefined) return { id: segment.id, revision: segment.revision, text: segment.text };
  return { id: segment.id, revision: segment.revision, text: segment.text, translation: segment.translation };
}

export type CaptionTranslationResult = { ok: boolean; translation?: TranslationState; error?: string; block?: string };

export async function setCaptionTranslation(sid: string, run: string, targetLanguage: string | null): Promise<CaptionTranslationResult> {
  const controller = new AbortController();
  const timer = setTimeout(() => { try { controller.abort(); } catch {} }, REQUEST_TIMEOUT_MS);
  try {
    const response = await writeFetch("/api/meetings/captions/translation", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sid, run, target_language: targetLanguage }),
      signal: controller.signal,
    });
    let body: unknown = null;
    try {
      body = JSON.parse(await response.text());
    } catch {
      return { ok: false, error: `HTTP ${response.status}` };
    }
    if (!isRecord(body)) return { ok: false, error: `HTTP ${response.status}` };
    if (response.ok && body.ok === true) {
      const translation = parseTranslationState(body.translation);
      if (translation === undefined) return { ok: true };
      return { ok: true, translation };
    }
    const error = typeof body.error === "string" && body.error ? body.error
      : typeof body.block === "string" && body.block ? body.block
      : `HTTP ${response.status}`;
    return { ok: false, error, block: typeof body.block === "string" ? body.block : undefined };
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") return { ok: false, error: "timeout" };
    return { ok: false, error: error instanceof Error ? error.message : "network" };
  } finally {
    clearTimeout(timer);
  }
}

export function captionTranslationTargetError(result: CaptionTranslationResult): string | null {
  if (result.ok) return null;
  if (result.block === "caption-translation-disabled") return "이 서버에서는 자막 번역을 사용할 수 없습니다.";
  if (result.block && result.error && result.error !== result.block) return result.error;
  return "자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.";
}

async function readCapped(response: Response, controller: AbortController): Promise<string | null> {
  const signal = controller.signal;
  const body = response.body;
  if (!body) {
    const text = await response.text();
    return new TextEncoder().encode(text).length > RESPONSE_MAX ? null : text;
  }
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      if (signal.aborted) {
        try { await reader.cancel(); } catch {}
        signal.throwIfAborted();
      }
      const next = await reader.read();
      if (next.done) break;
      const value = next.value;
      if (value) {
        total += value.byteLength;
        if (total > RESPONSE_MAX) {
          try { await reader.cancel(); } catch {}
          try { controller.abort(); } catch {}
          return null;
        }
        chunks.push(value);
      }
    }
  } finally {
    try { reader.releaseLock(); } catch {}
  }
  const merged = new Uint8Array(total);
  let at = 0;
  for (const chunk of chunks) { merged.set(chunk, at); at += chunk.byteLength; }
  return new TextDecoder().decode(merged);
}

function retryAfterMs(headers: Headers): number | null {
  const raw = headers.get("retry-after");
  if (!raw) return null;
  const seconds = Number(raw.trim());
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  return Math.min(Math.floor(seconds * 1000), RETRY_AFTER_MAX_MS);
}

function sleep(ms: number, generation: AbortSignal, reconnecting = false): Promise<void> {
  return new Promise((resolve) => {
    if (generation.aborted) { resolve(); return; }
    const retryOnOnline = reconnecting && typeof window !== "undefined" && navigator.onLine === false;
    const done = () => {
      clearTimeout(timer);
      generation.removeEventListener("abort", done);
      if (retryOnOnline) window.removeEventListener("online", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    generation.addEventListener("abort", done, { once: true });
    if (retryOnOnline) window.addEventListener("online", done, { once: true });
  });
}

function snapshotDelay(started: number, waited: boolean): number {
  return waited ? Math.max(0, Math.ceil(POLL_MS - (performance.now() - started))) : POLL_MS;
}

function parseViewerLine(value: unknown): CaptionLine | null {
  if (!isRecord(value) || !isSegmentId(value.id) || !isSegmentRevision(value.revision) || !validText(value.text)) return null;
  const translation = parseLineTranslation(value.translation);
  if (translation === undefined) return { id: value.id, revision: value.revision, text: value.text };
  return { id: value.id, revision: value.revision, text: value.text, translation };
}

export function parseViewerCaption(value: unknown): CaptionText | null | undefined {
  if (!isRecord(value) || value.ok !== true) return undefined;
  const captions = value.captions;
  if (captions === null) return null;
  if (!isRecord(captions) || !Array.isArray(captions.finals) || captions.finals.length > 3
    || !isSafeInt(captions.input_gaps, 0, CURSOR_MAX)) return undefined;
  const finals: CaptionLine[] = [];
  for (const item of captions.finals) {
    const line = parseViewerLine(item);
    if (!line || line.id <= (finals.at(-1)?.id ?? 0)) return undefined;
    finals.push(line);
  }
  const partial = parseViewerLine(captions.partial);
  if (captions.partial !== null && (!partial || partial.id <= (finals.at(-1)?.id ?? 0))) return undefined;
  const translation = parseTranslationState(captions.translation);
  if (translation === undefined) return { finals, partial, inputGaps: captions.input_gaps };
  return { finals, partial, inputGaps: captions.input_gaps, translation };
}

export async function watchViewerCaptions(
  sid: string, signal: AbortSignal, onChange: (captions: ViewerCaption | null) => void,
): Promise<void> {
  const query = new URLSearchParams({ id: sid, part: "captions", after: "initial" });
  let current: ViewerCaption | null = null;
  while (!signal.aborted) {
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal.addEventListener("abort", abort, { once: true });
    const timer = setTimeout(abort, REQUEST_TIMEOUT_MS);
    let captions: ViewerCaption | null = null;
    let retrying = false;
    let delay = RETRY_MS[0];
    let again = true;
    const started = performance.now();
    try {
      const response = await pageFetch(`/api/meetings/session?${query}`, {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (response.ok) {
        const text = await readCapped(response, controller);
        const body: unknown = text === null ? null : JSON.parse(text);
        const parsed = parseViewerCaption(body);
        again = parsed !== undefined;
        captions = parsed ? { kind: "live", ...parsed } : null;
        delay = POLL_MS;
        if (isRecord(body) && typeof body.revision === "string" && VIEWER_REVISION_RE.test(body.revision)) {
          query.set("after", body.revision);
          delay = snapshotDelay(started, body.waited === true);
        }
      } else {
        again = response.status === 408 || response.status === 429 || response.status >= 500;
        retrying = again;
      }
    } catch (error) {
      again = !(error instanceof SyntaxError);
      retrying = again;
    } finally {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
      controller.abort();
    }
    if (signal.aborted) return;
    if (retrying && current) captions = current.kind === "retrying" ? current : { kind: "retrying", finals: current.finals };
    if (captions !== current) {
      current = captions;
      onChange(captions);
    }
    if (!again) return;
    await sleep(delay, signal, retrying);
  }
}

export function createCaptionResults(options: { onTerminal: (value: { generation: AbortSignal; reason: CaptionUnavailable }) => void }): {
  accept(event: CaptionInputEvent): void;
  get(): CaptionView;
  subscribe(listener: () => void): () => void;
} {
  let view: CaptionView = { kind: "hidden" };
  const listeners = new Set<() => void>();
  let epoch = 0;
  let tail: Promise<void> = Promise.resolve();
  let lease: {
    sid: SessionId; run: RunId; sampleRate: number; generation: AbortSignal;
    controller: AbortController; cursor: Cursor | null; evicted: Cursor | null; retries: number; connectionRetries: number; inputRetrying: boolean;
  } | null = null;
  const notify = () => {
    for (const listener of [...listeners]) {
      try { listener(); } catch {}
    }
  };
  const setView = (next: CaptionView) => {
    view = next;
    notify();
  };
  const visibleFinals = (sid: SessionId) => "finals" in view && view.sid === sid ? view.finals : [];
  const setRetrying = (sid: SessionId) => {
    const run = lease?.sid === sid ? lease.run : null;
    if (view.kind === "retrying" && view.sid === sid && view.run === run) return;
    setView({ kind: "retrying", sid, run, finals: visibleFinals(sid) });
  };
  const terminal = (target: { generation: AbortSignal } | null, reason: CaptionUnavailable, sid: SessionId | null) => {
    if (reason === "disabled") {
      setView({ kind: "hidden" });
    } else if (sid) {
      setView({ kind: "failed", sid, reason });
    } else {
      setView({ kind: "hidden" });
    }
    if (target) {
      try { options.onTerminal({ generation: target.generation, reason }); } catch {}
    }
  };
  const current = () => lease;
  const pump = async (id: number) => {
    for (;;) {
      const held = current();
      if (!held || id !== epoch) return;
      const signal = held.controller.signal;
      if (signal.aborted) return;
      const controller = new AbortController();
      const onAbort = () => controller.abort();
      signal.addEventListener("abort", onAbort, { once: true });
      const timer = setTimeout(() => { try { controller.abort(); } catch {} }, REQUEST_TIMEOUT_MS);
      let status = 0;
      let headers: Headers | null = null;
      let text: string | null = null;
      const started = performance.now();
      try {
        const response = await writeFetch("/api/meetings/captions/snapshot", {
          method: "POST",
          credentials: "same-origin",
          cache: "no-store",
          headers: { "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: held.sid, run: held.run, cursor: held.cursor ?? undefined, wait: true }),
          signal: controller.signal,
        });
        if (signal.aborted) return;
        status = response.status;
        headers = response.headers;
        text = await readCapped(response, controller);
        if (signal.aborted) return;
      } catch {
        if (signal.aborted) return;
        setRetrying(held.sid);
        const wait = RETRY_MS[Math.min(held.connectionRetries++, RETRY_MS.length - 1)];
        signal.removeEventListener("abort", onAbort);
        clearTimeout(timer);
        await sleep(wait, signal, true);
        continue;
      } finally {
        signal.removeEventListener("abort", onAbort);
        clearTimeout(timer);
      }
      if (text === null) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "protocol", sid);
        return;
      }
      if (status === 408 || status === 429 || (status >= 500 && status <= 599)) {
        let disabled = false;
        try {
          const body: unknown = JSON.parse(text);
          disabled = isRecord(body) && body.block === "caption-disabled";
        } catch {}
        if (status === 503 && disabled) {
          lease = null;
          epoch += 1;
          terminal({ generation: held.generation }, "disabled", null);
          return;
        }
        const connectionFailure = status === 408 || status === 502 || status === 503 || status === 504;
        if (!connectionFailure && held.retries >= RETRY_MAX) {
          const sid = held.sid;
          lease = null;
          epoch += 1;
          terminal({ generation: held.generation }, "unavailable", sid);
          return;
        }
        const attempt = connectionFailure ? held.connectionRetries++ : held.retries++;
        setRetrying(held.sid);
        const hinted = headers ? retryAfterMs(headers) : null;
        const wait = hinted ?? RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)];
        await sleep(Math.max(RETRY_MS[0], wait), signal, true);
        continue;
      }
      if (status === 400) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "protocol", sid);
        return;
      }
      if (status === 401 || status === 403) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "forbidden", sid);
        return;
      }
      if (status === 404 || status === 409) {
        if (status === 409) {
          try {
            const body: unknown = JSON.parse(text);
            if (isRecord(body) && body.block === "caption-stale-run" && body.retryable === true) {
              setRetrying(held.sid);
              await sleep(RETRY_MS[0], signal, true);
              continue;
            }
          } catch {}
        }
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "stale", sid);
        return;
      }
      if (status !== 200) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "protocol", sid);
        return;
      }
      let parsed: ParsedSnapshot | null = null;
      let waited = false;
      try {
        const body: unknown = JSON.parse(text);
        const expected: CaptionRun = {
          sid: held.sid,
          run: held.run,
          sampleRate: held.sampleRate,
          generation: held.generation,
        };
        const result = parseSnapshot(body, expected);
        if (result.kind === "accepted") parsed = result.value;
        waited = isRecord(body) && body.waited === true;
      } catch {
        parsed = null;
      }
      if (!parsed) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        terminal({ generation: held.generation }, "protocol", sid);
        return;
      }
      if (held.cursor !== null) {
        if (parsed.cursor < held.cursor) {
          const sid = held.sid;
          lease = null;
          epoch += 1;
          terminal({ generation: held.generation }, "protocol", sid);
          return;
        }
        if (!parsed.reset && held.cursor < parsed.evictedThrough) {
          const sid = held.sid;
          lease = null;
          epoch += 1;
          terminal({ generation: held.generation }, "protocol", sid);
          return;
        }
      }
      if (parsed.failed) {
        const sid = held.sid;
        lease = null;
        epoch += 1;
        const reason = parsed.failReason === "budget-exhausted" ? "budget"
          : parsed.failReason === "unsupported-language" ? "unsupported-language" : "unavailable";
        terminal({ generation: held.generation }, reason, sid);
        return;
      }
      held.retries = 0;
      held.connectionRetries = 0;
      const resynced = parsed.reset || parsed.evictedThrough > (held.evicted ?? 0);
      held.cursor = parsed.cursor;
      held.evicted = parsed.evictedThrough;
      if (signal.aborted) return;
      if (!held.inputRetrying) setView({
        kind: "live", sid: held.sid, run: held.run,
        finals: parsed.finals.map(toLine), partial: parsed.partial ? toLine(parsed.partial) : null,
        resynced, inputGaps: parsed.gaps, translation: parsed.translation,
      });
      await sleep(snapshotDelay(started, waited), signal);
    }
  };
  const start = (run: CaptionRun) => {
    epoch += 1;
    if (lease) {
      try { lease.controller.abort(); } catch {}
    }
    const id = epoch;
    const next: NonNullable<typeof lease> = {
      sid: run.sid, run: run.run, sampleRate: run.sampleRate, generation: run.generation,
      controller: new AbortController(), cursor: null, evicted: null, retries: 0, connectionRetries: 0, inputRetrying: false,
    };
    const abort = () => next.controller.abort();
    run.generation.addEventListener("abort", abort, { once: true });
    lease = next;
    if (view.kind === "retrying" && view.sid === run.sid) setRetrying(run.sid);
    else setView({ kind: "waiting", sid: run.sid });
    const previous = tail;
    tail = (async () => {
      try { await previous; } catch {}
      try { await pump(id); } finally { run.generation.removeEventListener("abort", abort); }
    })().catch(() => {});
  };
  const clear = (generation: AbortSignal, sid: SessionId | null, reason: CaptionEmptyReason) => {
    const held = lease;
    if (held && held.generation !== generation) return;
    epoch += 1;
    if (held) {
      try { held.controller.abort(); } catch {}
    }
    lease = null;
    if (reason === "closed" || reason === "disabled" || !sid) {
      setView({ kind: "hidden" });
    } else if (reason === "paused") {
      setView({ kind: "paused", sid, finals: visibleFinals(sid) });
    } else if (reason === "retrying") {
      setRetrying(sid);
    } else if (reason === "waiting") {
      setView({ kind: "waiting", sid });
    } else if (reason === "gesture") {
      setView({ kind: "tap", sid });
    } else {
      setView({ kind: "failed", sid, reason });
    }
  };
  return {
    accept(event) {
      if (event.kind === "running") {
        const value = event.value;
        if (!value || value.generation.aborted) return;
        if (typeof value.sid !== "string" || !value.sid) return;
        if (typeof value.run !== "string" || !RUN_RE.test(value.run)) return;
        if (!Number.isSafeInteger(value.sampleRate) || value.sampleRate < 8000 || value.sampleRate > 96000) return;
        const held = lease;
        if (held && held.generation === value.generation && held.sid === value.sid && held.run === value.run) return;
        start(value);
      } else if (event.kind === "transport") {
        const held = lease;
        if (!held || held.generation !== event.generation || event.generation.aborted) return;
        held.inputRetrying = event.retrying;
        if (event.retrying) setRetrying(held.sid);
      } else {
        clear(event.generation, event.sid, event.reason);
      }
    },
    get() {
      return view;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
}
