import { getNativeBridge } from "../../lib/native-bridge.ts";

// 녹음 마이크 고르기와 마이크 정보(2026-10-13). 엉뚱한 장치(가상 마이크 등)가 기본으로 잡히면
// 녹음은 되는데 소리가 없다. 고른 장치는 이 기기에만 기억한다.
const KEY = "ax-meetings-mic-device";
const SYSTEM_AUDIO_KEY = "ax-meetings-system-audio";
let unsavedMic: string | null = null;
let unsavedInputKind: RecordingInputKind | null = null;

export const SYSTEM_AUDIO_LABEL = "시스템 소리";
export const SYSTEM_AUDIO_UNSUPPORTED = "이 브라우저에서는 시스템 소리를 공유할 수 없습니다. 데스크톱 Chrome 또는 Edge에서 열거나 마이크를 선택하세요.";
export const SYSTEM_AUDIO_START_ENDED = "녹음을 시작하기 전에 소리 공유가 끊겼습니다. 녹음 시작을 다시 눌러 소리를 공유하세요.";
const MAC_AUDIO_UNSUPPORTED = "이 Mac에서는 시스템 소리를 녹음할 수 없습니다. macOS 14.2 이상에서 다시 시도하거나 마이크를 골라 녹음하세요.";
const MAC_AUDIO_DENIED = "시스템 소리를 받지 못했습니다. 시스템 설정 > 개인 정보 및 보안에서 RealMinute의 시스템 오디오 녹음 권한을 확인하거나 기본 마이크를 선택하세요.";
const MAC_AUDIO_CANCELLED = "시스템 소리 공유가 취소되거나 차단됐습니다. 녹음 시작을 다시 누르고 시스템 소리 공유를 선택하세요. 계속 차단되면 시스템 설정에서 권한을 확인하거나 기본 마이크를 선택하세요.";

export type SystemAudioShareFailure = "no-audio" | "ended";

export class SystemAudioShareError extends Error {
  readonly reason: SystemAudioShareFailure;
  constructor(reason: SystemAudioShareFailure, message: string) {
    super(message);
    this.reason = reason;
  }
}

export type RecordingInput = { kind: "mic"; deviceId: string } | { kind: "system" };
export type RecordingInputKind = RecordingInput["kind"];

export interface MicDevice { deviceId: string; label: string }

export function pickedMic(): string {
  if (unsavedMic !== null) return unsavedMic;
  try { return localStorage.getItem(KEY) || ""; } catch { return ""; }
}

export function setPickedMic(deviceId: string): void {
  try {
    if (deviceId) localStorage.setItem(KEY, deviceId);
    else localStorage.removeItem(KEY);
    unsavedMic = null;
  } catch { unsavedMic = deviceId; }
}

export function pickedInput(): RecordingInput {
  if (unsavedInputKind === "system") return { kind: "system" };
  if (unsavedInputKind === null) {
    try {
      if (localStorage.getItem(SYSTEM_AUDIO_KEY) === "true") return { kind: "system" };
    } catch {}
  }
  return { kind: "mic", deviceId: pickedMic() };
}

export function setPickedInput(input: RecordingInput): void {
  if (input.kind === "mic") setPickedMic(input.deviceId);
  try {
    if (input.kind === "system") localStorage.setItem(SYSTEM_AUDIO_KEY, "true");
    else localStorage.removeItem(SYSTEM_AUDIO_KEY);
    unsavedInputKind = null;
  } catch { unsavedInputKind = input.kind; }
}

const appSharesSound = () => getNativeBridge()?.knows("systemAudioRecording") ?? false;
const desktopApi = () => (typeof window !== "undefined" ? window.realminuteDesktop : undefined);
const desktopAudio = () => desktopApi()?.systemAudio;
export const macSystemAudio = () => desktopAudio()?.mac === true;
export const systemAudioUnsupported = () => macSystemAudio() ? MAC_AUDIO_UNSUPPORTED : SYSTEM_AUDIO_UNSUPPORTED;

const activeCapture = new Set<MediaStream>();
let boundRelease: unknown = null;
let captureGeneration = 0;

export function stopCapture(stream: MediaStream): void {
  activeCapture.delete(stream);
  for (const track of stream.getTracks()) {
    if (track.readyState !== "ended") track.stop();
  }
}

export function releaseSystemAudio(): void {
  captureGeneration++;
  for (const stream of activeCapture) stopCapture(stream);
}

function bindRelease(): void {
  const onReleaseCapture = desktopApi()?.onReleaseCapture;
  if (!onReleaseCapture || onReleaseCapture === boundRelease) return;
  boundRelease = onReleaseCapture;
  onReleaseCapture(releaseSystemAudio);
}

export const systemAudioLabel = () => (appSharesSound() ? "마이크 + 시스템 소리" : SYSTEM_AUDIO_LABEL);

export function systemAudioAvailable(): boolean {
  bindRelease();
  if (desktopAudio()?.supported === false) return false;
  if (appSharesSound()) return true;
  return typeof navigator.mediaDevices?.getDisplayMedia === "function";
}

export function hasLiveSystemAudio(stream: MediaStream): boolean {
  return stream.getAudioTracks().some((track) => track.readyState === "live");
}

export async function openSystemAudio(): Promise<MediaStream> {
  const mac = macSystemAudio();
  if (!systemAudioAvailable()) throw new Error(systemAudioUnsupported());
  const generation = captureGeneration;
  let stream: MediaStream;
  try {
    const options: DisplayMediaStreamOptions & { systemAudio: "include" } = { video: true, audio: true, systemAudio: "include" };
    stream = await navigator.mediaDevices.getDisplayMedia(options);
  } catch (err: unknown) {
    const name = err && typeof err === "object" && "name" in err ? err.name : "";
    if (name === "NotAllowedError" || name === "AbortError") {
      throw new Error(mac ? MAC_AUDIO_CANCELLED : "소리 공유가 취소됐거나 차단됐습니다. 녹음 시작을 다시 눌러 소리 공유를 허용하세요.");
    }
    throw new Error("시스템 소리 공유를 열 수 없습니다. 이 페이지에서 녹음 시작을 다시 누르세요.");
  }
  if (mac && generation !== captureGeneration) {
    stopCapture(stream);
    throw new SystemAudioShareError("ended", SYSTEM_AUDIO_START_ENDED);
  }
  if (!hasLiveSystemAudio(stream)) {
    stopCapture(stream);
    throw new SystemAudioShareError("no-audio", mac ? MAC_AUDIO_DENIED : "공유한 곳에서 소리를 받지 못했습니다. 녹음 시작을 다시 누르고 회의 탭의 오디오 공유 또는 전체 화면의 시스템 오디오 공유를 켜세요.");
  }
  for (const track of stream.getVideoTracks()) {
    track.stop();
    stream.removeTrack(track);
  }
  if (hasLiveSystemAudio(stream)) {
    if (desktopApi()?.onReleaseCapture) activeCapture.add(stream);
    return stream;
  }
  stopCapture(stream);
  throw new SystemAudioShareError("ended", SYSTEM_AUDIO_START_ENDED);
}

/** 이 PC의 마이크 목록. 마이크 권한을 준 적이 없으면 이름이 비어 있다. */
export async function listMics(): Promise<MicDevice[]> {
  try {
    const all = await navigator.mediaDevices.enumerateDevices();
    return all
      .filter((d) => d.kind === "audioinput" && d.deviceId !== "default" && d.deviceId !== "communications")
      .map((d) => ({ deviceId: d.deviceId, label: d.label }));
  } catch {
    return [];
  }
}

/** 고른 마이크로 연다. 그 장치가 없어졌으면 기본 마이크로 연다. */
export async function openMic(deviceId = pickedMic()): Promise<MediaStream> {
  if (deviceId) {
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: { deviceId: { exact: deviceId } } });
    } catch (err: unknown) {
      const name = (err as { name?: string })?.name;
      if (name !== "OverconstrainedError" && name !== "NotFoundError") throw err;
      setPickedMic("");
    }
  }
  return navigator.mediaDevices.getUserMedia({ audio: true });
}

/** 서버에 남길 마이크 정보(recording.clean_mic_info와 같은 칸). */
export function micInfo(stream: MediaStream, deviceCount: number): Record<string, unknown> {
  const track = stream.getAudioTracks?.()[0];
  if (!track) return {};
  let s: MediaTrackSettings = {};
  try { s = track.getSettings(); } catch { /* 옛 브라우저 */ }
  return {
    label: track.label || "",
    device_count: deviceCount,
    muted: track.muted,
    ready_state: track.readyState,
    picked: Boolean(pickedMic()),
    settings: {
      sample_rate: s.sampleRate,
      channel_count: s.channelCount,
      echo_cancellation: s.echoCancellation,
      noise_suppression: s.noiseSuppression,
      auto_gain_control: s.autoGainControl,
    },
  };
}
