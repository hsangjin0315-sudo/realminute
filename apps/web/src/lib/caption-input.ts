import { writeFetch } from "./csrf.ts";

type CaptureState =
  | { kind: "preparing"; stream: MediaStream; expectedSid: string | null }
  | { kind: "recording"; stream: MediaStream; sid: string | null; noteRevision?: string; relayResumeId?: string }
  | { kind: "paused" };
export type SessionId = string & { readonly __brand: "CaptionSessionId" };
export type RunId = string & { readonly __brand: "CaptionRunId" };
export type CaptionRun = Readonly<{
  sid: SessionId;
  run: RunId;
  sampleRate: number;
  generation: AbortSignal;
}>;
export type CaptionUnavailable = "disabled" | "unavailable" | "forbidden" | "stale" | "protocol" | "budget" | "unsupported-language";
export type CaptionEmptyReason = "waiting" | "retrying" | "paused" | "closed" | "gesture" | CaptionUnavailable;
export type CaptionInputEvent =
  | { kind: "running"; value: CaptionRun }
  | { kind: "transport"; generation: AbortSignal; retrying: boolean }
  | { kind: "empty"; generation: AbortSignal; sid: SessionId | null; reason: CaptionEmptyReason };
export interface CaptionInput {
  update(state: CaptureState): void;
  invalidate(value: { generation: AbortSignal; reason: CaptionUnavailable }): void;
  close(): void;
}

type Reply = { kind: "accepted"; value: unknown }
  | { kind: "retry" | "run-missing" | "run-exists" | "resume-pending" | "disabled" | "refused" };
type Packet = { buffer: ArrayBuffer; sequence: number; offset: number };
type Admission = { run: RunId; pcmStream: boolean };
type Binding = { sid: SessionId; noteRevision?: string; relayResumeId?: string };
type Capture = { bind(binding: Binding): void; stop(): Promise<void> };
type WaitingPacket = Packet & { capturedAt: number };
type StreamEnd = "http" | "retry" | "run-missing" | "disabled" | "refused" | "stopped";

const MAX_WAITING_FRAMES = 4;
const MAX_STARTUP_FRAMES = 20;
const STARTUP_MAX_AGE_MS = 10_000;
const RESEND_MAX_AGE_MS = 500;
const MAX_IN_FLIGHT_FRAMES = 8;
const STREAM_REPLY_MS = 4000;
const STREAM_RETRY_MS = 250;
const RUN_RE = /^[0-9a-f]{32}$/;
const WORKLET_MODULE = "./caption-processor.js";
const RELAY_RESUME_WAIT_MS = 75_000;
const RETRY_MS = 1000;
const MAX_RETRY_MS = 4000;
const RUN_CONFLICT_WAIT_MS = 6500;

function isSessionId(value: string): value is SessionId {
  return value.length > 0;
}

function isRunId(value: unknown, sampleRate: unknown, contextRate: number): value is RunId {
  return typeof value === "string" && RUN_RE.test(value) && sampleRate === contextRate;
}

function packet(value: unknown): value is Packet {
  return typeof value === "object" && value !== null && "buffer" in value
    && value.buffer instanceof ArrayBuffer && value.buffer.byteLength > 0 && value.buffer.byteLength <= 49152
    && "sequence" in value && typeof value.sequence === "number" && Number.isSafeInteger(value.sequence) && value.sequence >= 0
    && "offset" in value && typeof value.offset === "number" && Number.isSafeInteger(value.offset) && value.offset >= 0;
}

async function request(path: string, body: BodyInit, binary = false, signal?: AbortSignal): Promise<Reply> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal?.aborted) return { kind: "refused" };
  signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(abort, 1000);
  try {
    const response = await writeFetch(`/api/meetings/caption-input/${path}`, {
      method: "POST", body, signal: controller.signal,
      headers: { "X-Requested-With": "XMLHttpRequest", "Content-Type": binary ? "application/octet-stream" : "application/json" },
    });
    const transient = response.status === 408 || response.status === 429 || response.status >= 500;
    if (!response.ok && response.status !== 409 && !transient) return { kind: "refused" };
    let value: unknown;
    try {
      value = await response.json();
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      return { kind: transient ? "retry" : "refused" };
    }
    if (response.ok && typeof value === "object" && value !== null && "ok" in value && value.ok === true) {
      return { kind: "accepted", value };
    }
    const block = typeof value === "object" && value !== null && "block" in value ? value.block : null;
    if (response.status === 409) {
      if (path === "open" && block === "caption-resume-pending") return { kind: "resume-pending" };
      if (path === "open" && block === "caption-run-exists") return { kind: "run-exists" };
      if (path === "open" && block === "caption-busy") return { kind: "retry" };
      if (binary && block === "caption-unknown-run") return { kind: "run-missing" };
    }
    if (block === "caption-disabled") return { kind: "disabled" };
    return { kind: transient ? "retry" : "refused" };
  } catch {
    return { kind: "retry" };
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

function waitForRetry(signal: AbortSignal, delay: number): Promise<void> {
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      window.removeEventListener("online", done);
      resolve();
    };
    const timer = setTimeout(done, delay);
    if (navigator.onLine === false) window.addEventListener("online", done, { once: true });
    signal.addEventListener("abort", done, { once: true });
    if (signal.aborted) done();
  });
}

function pcmMessage(frame: Packet): ArrayBuffer {
  const message = new Uint8Array(8 + frame.buffer.byteLength);
  const header = new DataView(message.buffer);
  header.setUint32(0, frame.sequence);
  header.setUint32(4, frame.offset);
  message.set(new Uint8Array(frame.buffer), 8);
  return message.buffer;
}

function connectPcm(
  sid: SessionId, run: RunId, sampleRate: number, signal: AbortSignal,
  pending: WaitingPacket[], takeFrame: (capturedSince: number) => WaitingPacket | undefined, connected: () => void,
  delivered: () => void, wasBound: boolean,
): { pump: () => void; ended: Promise<StreamEnd> } {
  let pump = () => {};
  const ended = new Promise<StreamEnd>((resolve) => {
    if (signal.aborted) { resolve("stopped"); return; }
    let socket: WebSocket;
    try {
      const url = new URL("/api/meetings/ws", location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      socket = new WebSocket(url);
    } catch {
      resolve(wasBound ? "retry" : "http");
      return;
    }
    let bound = false;
    let capturedSince = -Infinity;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stop = () => finish("stopped");
    const disconnect = () => finish(bound || wasBound ? "retry" : "http");
    function finish(reason: StreamEnd) {
      clearTimeout(timer);
      pump = () => {};
      signal.removeEventListener("abort", stop);
      socket.onopen = socket.onmessage = socket.onclose = socket.onerror = null;
      socket.close();
      resolve(reason);
    }
    function expectReply() {
      clearTimeout(timer);
      timer = setTimeout(disconnect, STREAM_REPLY_MS);
    }
    function fill() {
      const alreadySending = pending.length > 0;
      while (pending.length < MAX_IN_FLIGHT_FRAMES && socket.readyState === WebSocket.OPEN) {
        const frame = takeFrame(capturedSince);
        if (!frame) break;
        pending.push(frame);
        socket.send(pcmMessage(frame));
      }
      if (!alreadySending && pending.length > 0) expectReply();
    }
    signal.addEventListener("abort", stop, { once: true });
    socket.onopen = () => socket.send(JSON.stringify({ t: "caption.bind", sid, run }));
    socket.onclose = socket.onerror = disconnect;
    socket.onmessage = ({ data }: MessageEvent<unknown>) => {
      if (typeof data !== "string") return;
      let value: unknown;
      try { value = JSON.parse(data); } catch { disconnect(); return; }
      if (typeof value !== "object" || value === null || !("t" in value)) return;
      if (value.t !== (bound ? "caption.ack" : "caption.bound")) return;
      if ("block" in value) {
        finish(value.block === "caption-unknown-run" ? "run-missing"
          : value.block === "caption-stream-pressure" ? "retry"
          : value.block === "caption-disabled" ? "disabled" : "refused");
        return;
      }
      if (!bound) {
        if (!("sample_rate" in value) || value.sample_rate !== sampleRate || !("last_seq" in value)
          || !(value.last_seq === null || (typeof value.last_seq === "number" && Number.isSafeInteger(value.last_seq)))) {
          finish("refused");
          return;
        }
        const lastSeq = value.last_seq ?? -1;
        const now = performance.now();
        capturedSince = now - (wasBound ? RESEND_MAX_AGE_MS : STARTUP_MAX_AGE_MS);
        while (pending.length && (pending[0].sequence <= lastSeq || pending[0].capturedAt < capturedSince)) {
          pending.shift();
        }
        bound = true;
        pump = fill;
        clearTimeout(timer);
        for (const frame of pending) socket.send(pcmMessage(frame));
        connected();
      } else {
        if (!pending.length || !("seq" in value) || value.seq !== pending[0].sequence
          || !("ok" in value) || value.ok !== true) {
          disconnect();
          return;
        }
        pending.shift();
        clearTimeout(timer);
        delivered();
      }
      if (pending.length) expectReply();
      fill();
    };
    expectReply();
  });
  return { pump: () => pump(), ended };
}

function capture(
  stream: MediaStream,
  previous: Promise<void>,
  generation: AbortSignal,
  onOpen: (run: RunId, sampleRate: number) => void,
  onLost: (reason: CaptionEmptyReason, terminal: boolean) => void,
  onWaiting: (reason: "gesture" | "waiting" | "retrying") => void,
  onTransport: (retrying: boolean) => void,
): Capture {
  const context = new AudioContext({ latencyHint: "interactive" });
  const controller = new AbortController();
  const nodes = new Set<AudioNode>();
  let port: MessagePort | null = null;
  let stopped: Promise<void> | null = null;
  let busy = false;
  let settled = false;
  const waiting: WaitingPacket[] = [];
  let expiryTimer: ReturnType<typeof setTimeout> | undefined;
  let admission = Promise.resolve<Admission | null>(null);
  let send: (() => void) | undefined;
  let startup = true;
  let needsGesture = false;
  let activationTimer: ReturnType<typeof setTimeout> | undefined;
  const untilGesture = () => new Promise<boolean>((resolve) => {
    const kinds = ["pointerdown", "touchend", "keydown"] as const;
    const tap = () => { void context.resume().catch(() => {}); };
    const change = () => { if (context.state === "running") done(true); };
    const quit = () => done(false);
    function done(value: boolean) {
      for (const kind of kinds) window.removeEventListener(kind, tap, true);
      context.removeEventListener("statechange", change);
      generation.removeEventListener("abort", quit);
      controller.signal.removeEventListener("abort", quit);
      resolve(value);
    }
    for (const kind of kinds) window.addEventListener(kind, tap, true);
    context.addEventListener("statechange", change);
    generation.addEventListener("abort", quit, { once: true });
    controller.signal.addEventListener("abort", quit, { once: true });
    if (generation.aborted || controller.signal.aborted) quit();
    else change();
  });
  const activation = Promise.race([
    Promise.resolve().then(() => context.resume()).then(() => true, () => false),
    new Promise<boolean>((resolve) => { activationTimer = setTimeout(() => resolve(false), 1000); }),
  ]).finally(() => clearTimeout(activationTimer)).then((running) => {
    if (running || generation.aborted || controller.signal.aborted) return running;
    needsGesture = true;
    onWaiting("gesture");
    return untilGesture().finally(() => { needsGesture = false; });
  });
  const finish = (reason: CaptionEmptyReason, terminal: boolean) => {
    if (settled) return;
    settled = true;
    onLost(reason, terminal);
  };
  const active = () => !generation.aborted && !controller.signal.aborted;
  const closeRun = (sid: SessionId, run: RunId) => request("close", JSON.stringify({ session_id: sid, run }));
  const open = async (binding: Binding, recovering: boolean): Promise<Admission | null> => {
    const { sid, noteRevision, relayResumeId } = binding;
    const body = JSON.stringify({
      session_id: sid, sample_rate: context.sampleRate, note_revision: noteRevision, relay_resume_id: relayResumeId,
    });
    const relayDeadline = performance.now() + RELAY_RESUME_WAIT_MS;
    let conflictDeadline: number | null = null;
    let retryDelay = RETRY_MS;
    while (active()) {
      const reply = await request("open", body);
      if (reply.kind === "accepted") {
        const value = reply.value;
        const run = typeof value === "object" && value !== null && "run" in value ? value.run : null;
        const rate = typeof value === "object" && value !== null && "sample_rate" in value ? value.sample_rate : null;
        if (!isRunId(run, rate, context.sampleRate)) {
          if (active()) finish("protocol", true);
          return null;
        }
        if (!active()) {
          await closeRun(sid, run);
          return null;
        }
        if (typeof value === "object" && value !== null && "note_revision" in value && typeof value.note_revision === "string") {
          binding.noteRevision = value.note_revision;
        }
        return { run, pcmStream: typeof value === "object" && value !== null && "pcm_stream" in value && value.pcm_stream === true };
      }
      if (!active()) return null;
      if (reply.kind === "retry") {
        recovering = true;
        conflictDeadline = null;
        onWaiting("retrying");
        await waitForRetry(controller.signal, retryDelay);
        retryDelay = Math.min(retryDelay * 2, MAX_RETRY_MS);
        continue;
      }
      if (reply.kind === "run-exists") {
        conflictDeadline ??= performance.now() + RUN_CONFLICT_WAIT_MS;
        if (performance.now() < conflictDeadline) {
          recovering = true;
          onWaiting("retrying");
          await waitForRetry(controller.signal, RETRY_MS);
          continue;
        }
      }
      if (reply.kind === "resume-pending" && relayResumeId && performance.now() < relayDeadline) {
        onWaiting(recovering ? "retrying" : "waiting");
        await waitForRetry(controller.signal, RETRY_MS);
        continue;
      }
      finish(reply.kind === "disabled" ? "disabled" : "unavailable", true);
      return null;
    }
    return null;
  };
  const expire = () => {
    clearTimeout(expiryTimer);
    const now = performance.now();
    while (waiting.length && waiting[0].capturedAt + STARTUP_MAX_AGE_MS <= now) waiting.shift();
    if (waiting.length) expiryTimer = setTimeout(expire, waiting[0].capturedAt + STARTUP_MAX_AGE_MS - now);
  };
  let boundSid: SessionId | null = null;
  const stop = () => {
    if (stopped) return stopped;
    controller.abort();
    waiting.length = 0;
    clearTimeout(expiryTimer);
    window.removeEventListener("pagehide", pagehide);
    if (port) { port.onmessage = null; port.close(); }
    for (const node of nodes) { try { node.disconnect(); } catch {} }
    void context.close().catch(() => {});
    const sid = boundSid;
    stopped = admission.then(async (current) => {
      if (current && sid) await closeRun(sid, current.run);
    }).catch(() => {});
    return stopped;
  };
  const fail = () => { finish("unavailable", false); void stop(); };
  const pagehide = () => { finish("closed", false); void stop(); };
  window.addEventListener("pagehide", pagehide);
  const ready = (async () => {
    await context.audioWorklet.addModule(new URL(WORKLET_MODULE, import.meta.url).href);
    if (!active() || !await activation || !active()) return false;
    if (context.sampleRate < 8000 || context.sampleRate > 96000) {
      finish("unavailable", true);
      void stop();
      return false;
    }
    const source = context.createMediaStreamSource(stream);
    nodes.add(source);
    const processor = new AudioWorkletNode(context, "caption-pcm");
    nodes.add(processor);
    port = processor.port;
    processor.onprocessorerror = fail;
    processor.port.onmessage = (event: MessageEvent<unknown>) => {
      const frame = event.data;
      if (!packet(frame) || !active()) return;
      if (startup && waiting.length === MAX_STARTUP_FRAMES) waiting.shift();
      if (waiting.length < (startup ? MAX_STARTUP_FRAMES : MAX_WAITING_FRAMES)) {
        waiting.push({ ...frame, buffer: frame.buffer.slice(0), capturedAt: performance.now() });
        expire();
      }
      processor.port.postMessage(frame.buffer, [frame.buffer]);
      send?.();
    };
    source.connect(processor);
    processor.connect(context.destination);
    return true;
  })().catch(() => { fail(); return false; });

  return {
    bind(binding) {
      if (boundSid || !active()) return;
      const { sid } = binding;
      boundSid = sid;
      if (needsGesture) onWaiting("gesture");
      admission = previous.then(async () => {
        if (!active() || !await ready || !active()) return null;
        return open(binding, false);
      });
      void admission.then(async (initial) => {
        if (!initial || !active()) { void stop(); return; }
        let current = initial;
        let inputRetrying = false;
        const transport = (retrying: boolean) => {
          if (retrying === inputRetrying) return;
          inputRetrying = retrying;
          onTransport(retrying);
        };
        const takeFrame = (capturedSince = -Infinity) => {
          expire();
          while (waiting.length && waiting[0].capturedAt < capturedSince) waiting.shift();
          if (waiting.length <= MAX_WAITING_FRAMES) startup = false;
          return waiting.shift();
        };
        const reopen = async () => {
          onWaiting("retrying");
          admission = open(binding, true);
          const next = await admission;
          if (next && active()) {
            onOpen(next.run, context.sampleRate);
            inputRetrying = false;
            return next;
          }
          return null;
        };
        const drain = async () => {
          if (busy) return;
          busy = true;
          try {
            while (active()) {
              const frame = takeFrame();
              if (!frame) return;
              const query = new URLSearchParams({ session_id: sid, run: current.run, seq: String(frame.sequence),
                sample_offset: String(frame.offset), sample_rate: String(context.sampleRate) });
              const reply = await request(`frame?${query}`, frame.buffer, true, controller.signal);
              if (!active()) return;
              if (reply.kind === "run-missing" && binding.noteRevision !== undefined) {
                const next = await reopen();
                if (!next) return;
                current = next;
                transport(false);
              } else if (reply.kind === "accepted" || reply.kind === "retry") {
                transport(reply.kind === "retry");
              } else {
                finish(reply.kind === "disabled" ? "disabled" : "unavailable", true);
                return;
              }
            }
          } finally {
            busy = false;
            waiting.length = 0;
            clearTimeout(expiryTimer);
          }
        };
        onOpen(current.run, context.sampleRate);
        const pending: WaitingPacket[] = [];
        let wasBound = false;
        let retryDelay = STREAM_RETRY_MS;
        while (current.pcmStream && active()) {
          const connection = connectPcm(sid, current.run, context.sampleRate, controller.signal, pending, takeFrame, () => {
            wasBound = true;
            retryDelay = STREAM_RETRY_MS;
          }, () => transport(false), wasBound);
          send = connection.pump;
          const reason = await connection.ended;
          send = undefined;
          if (!active() || reason === "stopped") return;
          if (reason === "http") break;
          if (reason === "retry") {
            transport(true);
            await waitForRetry(controller.signal, retryDelay);
            retryDelay = Math.min(retryDelay * 2, MAX_RETRY_MS);
          } else if (reason === "run-missing" && binding.noteRevision !== undefined) {
            const next = await reopen();
            if (!next) return;
            current = next;
            wasBound = false;
          } else {
            finish(reason === "disabled" ? "disabled" : "unavailable", true);
            return;
          }
        }
        if (!active()) return;
        waiting.unshift(...pending);
        send = () => { void drain().catch(fail); };
        send();
      }).catch(fail);
    },
    stop,
  };
}

export function createCaptionInput(options?: boolean | { enabled?: boolean; onChange?: (event: CaptionInputEvent) => void }): CaptionInput {
  const enabled = typeof options === "boolean" ? options : (options?.enabled ?? false);
  const onChange = typeof options === "boolean" ? undefined : options?.onChange;
  type Capturing = {
    kind: "capturing";
    capture: Capture | null;
    controller: AbortController;
    stream: MediaStream;
    expectedSid: string | null;
    binding: Binding | null;
  };
  let state: { kind: "idle" } | Capturing | { kind: "closed" } = { kind: "idle" };
  let released = Promise.resolve();
  let hold: { stream: MediaStream; sid: string | null } | null = null;
  let lastGeneration: AbortSignal | null = null;
  let lastSid: SessionId | null = null;
  const emit = (event: CaptionInputEvent) => {
    try {
      onChange?.(event);
    } catch {
      release();
    }
  };
  const release = () => {
    if (state.kind !== "capturing") return;
    const current = state;
    state = { kind: "idle" };
    current.controller.abort();
    if (current.capture) released = current.capture.stop().catch(() => {});
  };
  const retire = (reason: CaptionEmptyReason) => {
    if (state.kind !== "capturing") return;
    const { controller, binding } = state;
    release();
    if (binding) emit({ kind: "empty", generation: controller.signal, sid: binding.sid, reason });
  };
  const prepare = (stream: MediaStream, expectedSid: string | null): Capturing => {
    const controller = new AbortController();
    const generation = controller.signal;
    const current: Capturing = { kind: "capturing", capture: null, controller, stream, expectedSid, binding: null };
    state = current;
    current.capture = capture(stream, released, generation,
      (run, sampleRate) => {
        if (state !== current || generation.aborted || !current.binding) return;
        emit({ kind: "running", value: { sid: current.binding.sid, run, sampleRate, generation } });
      },
      (reason, terminal) => {
        if (state !== current) return;
        if (terminal || !current.binding) hold = { stream, sid: current.binding?.sid ?? expectedSid };
        retire(reason);
      },
      (reason) => {
        if (state === current && current.binding && !generation.aborted) {
          emit({ kind: "empty", generation, sid: current.binding.sid, reason });
        }
      },
      (retrying) => {
        if (state === current && !generation.aborted) emit({ kind: "transport", generation, retrying });
      });
    return current;
  };
  return {
    update(input) {
      if (!enabled || state.kind === "closed") return;
      if (input.kind === "paused" || (input.kind === "recording" && !input.sid)) {
        hold = null;
        if (state.kind === "capturing") retire("paused");
        else if (lastGeneration && lastSid) emit({ kind: "empty", generation: lastGeneration, sid: lastSid, reason: "paused" });
        return;
      }
      const { stream } = input;
      const sid = input.kind === "recording" && input.sid && isSessionId(input.sid) ? input.sid : null;
      if (hold?.stream === stream && (!hold.sid || hold.sid === sid)) return;
      const existing = state.kind === "capturing" && state.stream === stream ? state : null;
      if (input.kind === "preparing" && (existing || hold?.stream === stream)) return;
      if (sid && existing?.binding?.sid === sid) return;
      const reusable = sid && existing && !existing.binding && (!existing.expectedSid || existing.expectedSid === sid);
      const expectedSid = input.kind === "preparing" ? input.expectedSid : sid;
      try {
        if (!reusable) retire("waiting");
        hold = null;
        const current = reusable ? existing : prepare(stream, expectedSid);
        if (sid && input.kind === "recording") {
          const binding = { sid, noteRevision: input.noteRevision, relayResumeId: input.relayResumeId };
          current.binding = binding;
          lastGeneration = current.controller.signal;
          lastSid = sid;
          current.capture?.bind(binding);
        }
      } catch {
        if (state.kind !== "capturing") return;
        const generation = state.controller.signal;
        hold = { stream, sid: expectedSid };
        release();
        if (!sid) return;
        lastGeneration = generation;
        lastSid = sid;
        emit({ kind: "empty", generation, sid, reason: "unavailable" });
      }
    },
    invalidate({ generation }) {
      if (state.kind !== "capturing" || state.controller.signal !== generation) return;
      hold = { stream: state.stream, sid: state.binding?.sid ?? state.expectedSid };
      release();
    },
    close() {
      if (state.kind === "closed") return;
      hold = null;
      if (state.kind === "capturing") retire("closed");
      else if (lastGeneration) emit({ kind: "empty", generation: lastGeneration, sid: null, reason: "closed" });
      lastGeneration = null;
      lastSid = null;
      state = { kind: "closed" };
    },
  };
}
