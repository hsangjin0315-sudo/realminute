export interface NativeCapabilities {
  ok: boolean;
  platform?: string;
  version?: string;
  features?: string[];
  serverOrigin?: string;
}

export interface NativeSyncResult {
  ok: boolean;
  scoped?: boolean;
  preserved?: boolean;
  /** The app opened the account it last confirmed; the server has not answered. */
  offline?: boolean;
  error?: string;
}

export interface NativeRecordingStartResult {
  ok: boolean;
  backgroundSupported?: boolean;
  recordingKey?: string;
  error?: string;
}

export interface NativeRecordingFinishedEvent {
  ok?: boolean;
  saved?: boolean;
  partial?: boolean;
  reachedLimit?: boolean;
  gapSeconds?: number;
  error?: string;
}

export interface NativeRecordingStateEvent {
  state: "recording" | "interrupted" | "resumed";
  manual?: boolean;
}

export interface NativeMicSilenceEvent {
  silent: boolean;
}

export interface NativeSegmentUploadStateEvent {
  state: "idle" | "uploading" | "retrying" | "finishing" | "completed" | "blocked" | "legacy" | "login";
  message: string;
  recordingKey?: string;
}

export interface NativeClaim {
  state: "recording" | "uploading" | "uploaded" | "blocked" | "discarded" | "missing";
  waiting: boolean;
  sessionId?: string;
  chunkTotal?: number;
  durationSeconds?: number;
  message?: string;
}

export type NativeSystemAudioState = "idle" | "picking" | "active" | "stopped";

export interface NativeSystemAudioEvent {
  state: NativeSystemAudioState;
  message: string;
}

export type NativeRecordingSnapshot =
  | {
      active: true;
      interrupted: boolean;
      manual: boolean;
      startedAt: number;
      micSilent: boolean;
      recordingKey?: string;
      preparedSessionId?: string;
    }
  | { active: false; finished?: NativeRecordingFinishedEvent };

function finishedResult(payload: Record<string, unknown>): NativeRecordingFinishedEvent {
  return {
    ok: typeof payload.ok === "boolean" ? payload.ok : undefined,
    saved: typeof payload.saved === "boolean" ? payload.saved : undefined,
    partial: typeof payload.partial === "boolean" ? payload.partial : undefined,
    reachedLimit: typeof payload.reachedLimit === "boolean" ? payload.reachedLimit : undefined,
    gapSeconds: typeof payload.gapSeconds === "number" ? payload.gapSeconds : undefined,
    error: typeof payload.error === "string" ? payload.error : undefined,
  };
}

export type NativeRecordingOwner = { principal: string } | { temporaryId: string };

export interface NativeKeptRecordings {
  own: { recordingKey: string; sessionId?: string }[];
  claims: { recordingKey: string; id: string }[];
  others: boolean;
}

export interface NativeIntakeRow {
  recordingKey: string;
  recordedAt: string;
  started: boolean;
}

export interface NativeLocalRecordingRow {
  key: string;
  date: string;
  bytes: number;
  status: "ready" | "uploading" | "retrying" | "blocked" | "sent" | "discarded";
  sent: boolean;
  partial: boolean;
  sessionId?: string;
  blockedReason?: string;
}

export interface NativeActionResult {
  ok: boolean;
  error?: string;
}

interface NativeMessageHandler {
  postMessage(body: Record<string, unknown>): void;
}

interface WebKitWindow extends Window {
  webkit?: {
    messageHandlers?: {
      realminuteNative?: NativeMessageHandler;
      realminuteNotifications?: { postMessage(message: Record<string, unknown>): Promise<unknown> };
    };
  };
}

interface ReplyDetail {
  id?: string;
  event?: string;
  payload?: Record<string, unknown>;
}

const DEFAULT_TIMEOUT_MS = 5000;
const RECORDING_TIMEOUT_MS = 15000;
/** The app uploads a whole recording before it answers. */
const INTAKE_TIMEOUT_MS = 6 * 60 * 60 * 1000;

const records = (value: unknown): Record<string, unknown>[] =>
  Array.isArray(value) ? value.filter((row): row is Record<string, unknown> => !!row && typeof row === "object") : [];

const actionResult = (reply: Record<string, unknown> | null): NativeActionResult => reply
  ? { ok: reply.ok === true, error: typeof reply.error === "string" ? reply.error : undefined }
  : { ok: false, error: "timeout" };

export class NativeBridge {
  private readonly handler: NativeMessageHandler;
  private readonly pending = new Map<string, {
    resolve: (value: Record<string, unknown> | null) => void;
    timer: ReturnType<typeof setTimeout>;
  }>();
  private readonly stateListeners = new Set<(event: NativeRecordingStateEvent) => void>();
  private readonly finishedListeners = new Set<(event: NativeRecordingFinishedEvent) => void>();
  private readonly uploadListeners = new Set<(event: NativeSegmentUploadStateEvent) => void>();
  private readonly verifiedListeners = new Set<() => void>();
  private readonly silenceListeners = new Set<(event: NativeMicSilenceEvent) => void>();
  private readonly systemAudioListeners = new Set<(event: NativeSystemAudioEvent) => void>();
  private readonly notificationOpenListeners = new Set<(tag: string) => void>();
  private readonly onReply: (ev: Event) => void;
  private cachedCapabilities: NativeCapabilities | null = null;
  private capabilitiesLoaded = false;
  private originRejected = false;
  private accountSync: Promise<NativeSyncResult | null> | null = null;
  private seq = 0;
  withheld = 0;

  constructor(handler: NativeMessageHandler) {
    this.handler = handler;
    this.onReply = (ev: Event) => this.handleEvent(ev);
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("realminute-native-reply", this.onReply);
    }
  }

  dispose(): void {
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("realminute-native-reply", this.onReply);
    }
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer);
      entry.resolve(null);
    }
    this.pending.clear();
  }

  private handleEvent(ev: Event): void {
    const detail = (ev as CustomEvent<ReplyDetail>).detail;
    if (!detail || typeof detail !== "object") return;
    if (typeof detail.id === "string") {
      const entry = this.pending.get(detail.id);
      if (!entry) return;
      this.pending.delete(detail.id);
      clearTimeout(entry.timer);
      const payload = detail.payload && typeof detail.payload === "object" ? detail.payload : null;
      entry.resolve(payload);
      return;
    }
    if (this.originRejected) return;
    if (typeof detail.event === "string" && detail.payload && typeof detail.payload === "object") {
      const payload = detail.payload;
      if (detail.event === "recordingState") {
        const state = payload.state;
        if (state === "recording" || state === "interrupted" || state === "resumed") {
          for (const listener of this.stateListeners) listener({ state, manual: payload.manual === true });
        }
      } else if (detail.event === "recordingFinished") {
        const finished = finishedResult(payload);
        for (const listener of this.finishedListeners) listener(finished);
      } else if (detail.event === "micSilence") {
        const silent = payload.silent;
        if (typeof silent === "boolean") {
          for (const listener of this.silenceListeners) listener({ silent });
        }
      } else if (detail.event === "systemAudioState") {
        const state = payload.state;
        if (state === "idle" || state === "picking" || state === "active" || state === "stopped") {
          const message = typeof payload.message === "string" ? payload.message : "";
          for (const listener of this.systemAudioListeners) listener({ state, message });
        }
      } else if (detail.event === "notificationOpened") {
        const tag = typeof payload.tag === "string" ? payload.tag : "";
        for (const listener of this.notificationOpenListeners) listener(tag);
      } else if (detail.event === "segmentUploadState") {
        const state = payload.state;
        if (
          state === "idle" || state === "uploading" || state === "retrying" ||
          state === "finishing" || state === "completed" || state === "blocked" || state === "legacy" || state === "login"
        ) {
          const event: NativeSegmentUploadStateEvent = {
            state,
            message: typeof payload.message === "string" ? payload.message : "",
            recordingKey: typeof payload.recordingKey === "string" ? payload.recordingKey : undefined,
          };
          if (state === "login" && this.knows("recordingUploadQueue")) this.notificationSessionExpired();
          for (const listener of this.uploadListeners) listener(event);
        }
      }
    }
  }

  private send(
    action: string,
    extra: Record<string, unknown> = {},
    timeoutMs: number = DEFAULT_TIMEOUT_MS,
  ): Promise<Record<string, unknown> | null> {
    if (this.originRejected && action !== "getCapabilities") {
      return Promise.resolve(null);
    }
    const id = `rm-${++this.seq}-${Date.now()}`;
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        if (!this.pending.delete(id)) return;
        resolve(null);
      }, timeoutMs);
      this.pending.set(id, { resolve, timer });
      try {
        this.handler.postMessage({ id, action, ...extra });
      } catch {
        this.pending.delete(id);
        clearTimeout(timer);
        resolve(null);
      }
    });
  }

  async getCapabilities(): Promise<NativeCapabilities | null> {
    if (this.capabilitiesLoaded) return this.originRejected ? null : this.cachedCapabilities;
    const reply = await this.send("getCapabilities");
    this.capabilitiesLoaded = true;
    if (!reply || reply.ok !== true) {
      this.cachedCapabilities = null;
      return null;
    }
    const serverOrigin = typeof reply.serverOrigin === "string" ? reply.serverOrigin : undefined;
    if (typeof window !== "undefined" && window.location?.origin) {
      if (!serverOrigin || serverOrigin !== window.location.origin) {
        this.originRejected = true;
        this.cachedCapabilities = null;
        return null;
      }
    }
    this.cachedCapabilities = {
      ok: true,
      platform: typeof reply.platform === "string" ? reply.platform : undefined,
      version: typeof reply.version === "string" ? reply.version : undefined,
      features: Array.isArray(reply.features)
        ? reply.features.filter((x): x is string => typeof x === "string")
        : [],
      serverOrigin,
    };
    return this.cachedCapabilities;
  }

  async hasCapability(feature: string): Promise<boolean> {
    const caps = await this.getCapabilities();
    return Boolean(caps?.features?.includes(feature));
  }

  knows(feature: string): boolean {
    return !this.originRejected && Boolean(this.cachedCapabilities?.features?.includes(feature));
  }

  get isAndroid(): boolean {
    return this.cachedCapabilities?.platform === "android";
  }

  get localRecording(): boolean {
    return this.isAndroid && this.knows("recording") && !this.knows("serverSegmentUpload");
  }

  async claimRecording(key: string): Promise<NativeClaim | null> {
    const reply = await this.send("claimRecording", { key });
    const state = reply?.ok === true ? reply.state : undefined;
    if (state !== "recording" && state !== "uploading" && state !== "uploaded"
      && state !== "blocked" && state !== "discarded" && state !== "missing") return null;
    return {
      state,
      waiting: reply?.waiting === true,
      sessionId: typeof reply?.sessionId === "string" ? reply.sessionId : undefined,
      chunkTotal: typeof reply?.chunkTotal === "number" ? reply.chunkTotal : undefined,
      durationSeconds: typeof reply?.durationSeconds === "number" ? reply.durationSeconds : undefined,
      message: typeof reply?.message === "string" ? reply.message : undefined,
    };
  }

  async setSystemAudio(on: boolean): Promise<boolean> {
    return (await this.send("setSystemAudio", { on }))?.ok === true;
  }

  async openServerSettings(): Promise<boolean> {
    return (await this.send("openServerSettings"))?.ok === true;
  }

  async requestNotifications(): Promise<{ ok: boolean; granted?: boolean } | null> {
    const reply = await this.send("requestNotifications");
    if (!reply) return null;
    return {
      ok: reply.ok === true,
      granted: typeof reply.granted === "boolean" ? reply.granted : undefined,
    };
  }

  async showNotification(title: string, body: string, tag: string, sessionId?: string, principal?: string): Promise<boolean> {
    return (await this.send("showNotification", {
      title, body, tag, ...(sessionId !== undefined && { sessionId }), ...(principal && { principal }),
    }))?.ok === true;
  }

  async notificationRoute(action: "pending" | "next" | "confirm" | "consume" | "clear" | "expire" | "clearPrevious", principal?: string, requestId?: string): Promise<unknown> {
    const revoke = action === "clear" || action === "expire";
    if (this.originRejected || (!this.knows("notificationRoutes") && !revoke && action !== "clearPrevious")) return null;
    if (revoke) this.accountSync = null;
    const handler = (window as WebKitWindow).webkit?.messageHandlers?.realminuteNotifications;
    if (!handler) return null;
    if (action === "expire") return handler.postMessage({ action: "clear", expired: true });
    return handler.postMessage({ action, ...(principal && { principal }), ...(requestId && { requestId }) });
  }

  async logout(): Promise<boolean> {
    return (await this.send("logout", {}, RECORDING_TIMEOUT_MS))?.ok === true;
  }

  onSystemAudio(listener: (event: NativeSystemAudioEvent) => void): () => void {
    this.systemAudioListeners.add(listener);
    return () => this.systemAudioListeners.delete(listener);
  }

  notificationSessionExpired(): void {
    this.accountSync = null;
    window.dispatchEvent(new Event("minutes-native-session-ended"));
  }

  syncAccount(): Promise<NativeSyncResult | null> {
    if (this.accountSync) return this.accountSync;
    const sync = this.requestAccountSync().then((result) => {
      if (this.accountSync === sync) {
        if (result?.ok && result.scoped && !result.offline) {
          for (const listener of this.verifiedListeners) listener();
          if (this.knows("recordingUploadQueue")) {
            window.dispatchEvent(new Event("minutes-native-account-verified"));
          }
        }
        if (result?.error === "login_expired") this.notificationSessionExpired();
        if (result?.error === "account_unverified") window.dispatchEvent(new Event("minutes-native-account-unverified"));
      }
      return result;
    }).finally(() => {
      if (this.accountSync === sync) this.accountSync = null;
    });
    this.accountSync = sync;
    return sync;
  }

  private async requestAccountSync(): Promise<NativeSyncResult | null> {
    const reply = await this.send("syncAccount");
    if (!reply) return null;
    return {
      ok: reply.ok === true,
      scoped: typeof reply.scoped === "boolean" ? reply.scoped : undefined,
      preserved: typeof reply.preserved === "boolean" ? reply.preserved : undefined,
      ...(reply.offline === true ? { offline: true } : {}),
      error: typeof reply.error === "string" ? reply.error : undefined,
    };
  }

  async clearAccount(): Promise<boolean> {
    const reply = await this.send("clearAccount");
    return reply?.ok === true;
  }

  async startRecording(startFields: Record<string, unknown> = {}, withSystemAudio = false): Promise<NativeRecordingStartResult> {
    const reply = await this.send("startRecording", { startFields, ...(withSystemAudio ? { withSystemAudio } : {}) }, RECORDING_TIMEOUT_MS);
    if (!reply) return { ok: false, error: "timeout" };
    return {
      ok: reply.ok === true,
      backgroundSupported: typeof reply.backgroundSupported === "boolean" ? reply.backgroundSupported : undefined,
      recordingKey: typeof reply.recordingKey === "string" ? reply.recordingKey : undefined,
      error: typeof reply.error === "string" ? reply.error : undefined,
    };
  }

  async stopRecording(): Promise<NativeRecordingFinishedEvent> {
    const reply = await this.send("stopRecording", {}, RECORDING_TIMEOUT_MS);
    if (!reply) return { ok: false, error: "timeout" };
    return { ...finishedResult(reply), ok: reply.ok === true };
  }

  async discardRecording(): Promise<NativeRecordingFinishedEvent> {
    const reply = await this.send("discardRecording", {}, RECORDING_TIMEOUT_MS);
    if (!reply) return { ok: false, error: "timeout" };
    return { ...finishedResult(reply), ok: reply.ok === true };
  }

  async getRecordingState(): Promise<NativeRecordingSnapshot | null> {
    const reply = await this.send("getRecordingState");
    if (reply?.ok !== true) return null;
    if (reply.active !== true) {
      const finished = reply.finished;
      return {
        active: false,
        finished: finished && typeof finished === "object" ? finishedResult(finished as Record<string, unknown>) : undefined,
      };
    }
    return {
      active: true,
      interrupted: reply.state === "interrupted",
      manual: reply.manual === true,
      startedAt: typeof reply.startedAt === "number" ? reply.startedAt : Date.now(),
      micSilent: reply.micSilent === true,
      recordingKey: typeof reply.recordingKey === "string" ? reply.recordingKey : undefined,
      preparedSessionId: typeof reply.preparedSessionId === "string" ? reply.preparedSessionId : undefined,
    };
  }

  /** Needs the "offlineStart" feature, as do startRecordingAs, listKept and answerClaim. */
  async saveOfflineShell(version: string, html: string): Promise<boolean> {
    return (await this.send("saveOfflineShell", { version, html }, RECORDING_TIMEOUT_MS))?.ok === true;
  }

  async withholdOfflineShell(): Promise<void> {
    this.withheld += 1;
    await this.send("withholdOfflineShell");
  }

  async startRecordingAs(
    owner: NativeRecordingOwner,
    startFields: Record<string, unknown> = {},
    withSystemAudio = false,
  ): Promise<NativeRecordingStartResult> {
    const reply = await this.send("startRecording",
      { startFields, ...owner, ...(withSystemAudio ? { withSystemAudio } : {}) }, RECORDING_TIMEOUT_MS);
    return {
      ...actionResult(reply),
      backgroundSupported: typeof reply?.backgroundSupported === "boolean" ? reply.backgroundSupported : undefined,
      recordingKey: typeof reply?.recordingKey === "string" ? reply.recordingKey : undefined,
    };
  }

  async listKept(names: string[]): Promise<NativeKeptRecordings | null> {
    const reply = await this.send("listKept", { names });
    if (reply?.ok !== true) return null;
    return {
      own: records(reply.own).flatMap(({ recordingKey, sessionId }) => typeof recordingKey === "string"
        ? [{ recordingKey, sessionId: typeof sessionId === "string" ? sessionId : undefined }] : []),
      claims: records(reply.claims).flatMap(({ recordingKey, id }) =>
        typeof recordingKey === "string" && typeof id === "string" ? [{ recordingKey, id }] : []),
      others: reply.others === true,
    };
  }

  async answerClaim(recordingKey: string, mine: boolean): Promise<NativeActionResult> {
    return actionResult(await this.send("answerClaim", { recordingKey, mine }, RECORDING_TIMEOUT_MS));
  }

  /** Needs the "recordingUploadQueue" feature. Returns only rows for the app's verified account. */
  async listRecordings(): Promise<NativeLocalRecordingRow[]> {
    const reply = await this.send("listRecordings");
    if (reply?.ok !== true) return [];
    const statuses = new Set(["ready", "uploading", "retrying", "blocked", "sent", "discarded"]);
    return records(reply.rows).flatMap((row) => {
      const key = typeof row.key === "string" && /^[0-9a-f]{32}$/.test(row.key) ? row.key : "";
      const status = typeof row.status === "string" && statuses.has(row.status)
        ? row.status as NativeLocalRecordingRow["status"] : "";
      if (!key || !status) return [];
      return [{
        key,
        date: typeof row.date === "string" ? row.date : "",
        bytes: typeof row.bytes === "number" ? row.bytes : 0,
        status,
        sent: row.sent === true || status === "sent",
        partial: row.partial === true,
        ...(typeof row.sessionId === "string" ? { sessionId: row.sessionId } : {}),
        ...(typeof row.blockedReason === "string" ? { blockedReason: row.blockedReason } : {}),
      }];
    });
  }

  async retryUpload(key: string): Promise<NativeActionResult> {
    return actionResult(await this.send("retryUpload", { key }, RECORDING_TIMEOUT_MS));
  }

  async deleteRecording(key: string): Promise<NativeActionResult> {
    return actionResult(await this.send("deleteRecording", { key }, RECORDING_TIMEOUT_MS));
  }

  /** Needs the "offlineIntake" feature. The app itself asks the server whether this is an administrator. */
  async listIntakes(): Promise<{ ok: boolean; rows: NativeIntakeRow[] }> {
    const reply = await this.send("listIntakes", {}, RECORDING_TIMEOUT_MS);
    if (reply?.ok !== true) return { ok: false, rows: [] };
    return {
      ok: true,
      rows: records(reply.rows).flatMap(({ recordingKey, recordedAt, started }) =>
        typeof recordingKey === "string" && typeof recordedAt === "string"
          ? [{ recordingKey, recordedAt, started: started === true }] : []),
    };
  }

  async receiveTemporary(recordingKey: string, inputs: Record<string, unknown>): Promise<NativeActionResult> {
    return actionResult(await this.send("receiveTemporary", { recordingKey, inputs }, INTAKE_TIMEOUT_MS));
  }

  onRecordingState(listener: (event: NativeRecordingStateEvent) => void): () => void {
    this.stateListeners.add(listener);
    return () => this.stateListeners.delete(listener);
  }

  onRecordingFinished(listener: (event: NativeRecordingFinishedEvent) => void): () => void {
    this.finishedListeners.add(listener);
    return () => this.finishedListeners.delete(listener);
  }

  onMicSilence(listener: (event: NativeMicSilenceEvent) => void): () => void {
    this.silenceListeners.add(listener);
    return () => this.silenceListeners.delete(listener);
  }

  onSegmentUploadState(listener: (event: NativeSegmentUploadStateEvent) => void): () => void {
    this.uploadListeners.add(listener);
    return () => this.uploadListeners.delete(listener);
  }

  onAccountVerified(listener: () => void): () => void {
    this.verifiedListeners.add(listener);
    return () => this.verifiedListeners.delete(listener);
  }

  onNotificationOpen(listener: (tag: string) => void): () => void {
    this.notificationOpenListeners.add(listener);
    return () => this.notificationOpenListeners.delete(listener);
  }
}

let singleton: NativeBridge | null = null;
let singletonHandler: NativeMessageHandler | null = null;

export function getNativeBridge(): NativeBridge | null {
  if (typeof window === "undefined") return null;
  const handler = (window as WebKitWindow).webkit?.messageHandlers?.realminuteNative;
  if (!handler || typeof handler.postMessage !== "function") {
    return null;
  }
  if (!singleton || singletonHandler !== handler) {
    singleton?.dispose();
    singleton = new NativeBridge(handler);
    singletonHandler = handler;
  }
  return singleton;
}

export function resetNativeBridgeForTest(): void {
  singleton?.dispose();
  singleton = null;
  singletonHandler = null;
}
