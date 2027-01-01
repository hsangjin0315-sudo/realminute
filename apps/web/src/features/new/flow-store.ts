import type { NativeSegmentUploadStateEvent, NativeSystemAudioState } from "../../lib/native-bridge.ts";
// 새 회의 흐름 상태. 아래 필드 이름은 App.tsx(머리글 알림)가 읽으므로 유지한다.
// (mode·stateText·tone·ring·ringRatio·isRecording·elapsedSec·jobActive·stage·stageText)
import { createStore } from "../../lib/store.ts";
import type { Tone } from "../../ui/status.tsx";
import type { MicProblem } from "./mic-silence.ts";
import type { RecordingInputKind, SystemAudioShareFailure } from "./mic.ts";

export function recStopDisplayLabel(label: string): string {
  return label === "마치기" ? "녹음 마치기" : label;
}

export type DockMode = "idle" | "recording" | "file-ready" | "uploading" | "short-gate" | "working" | "need-answer" | "done" | "error";

export type SystemAudioFeedback =
  | { kind: "signal" | "initial-quiet" | "quiet" | "no-signal" }
  | { kind: "silent"; minutes: number }
  | { kind: "fault"; reason: SystemAudioShareFailure; alongWith: string | null; message: string };

export interface FlowState {
  mode: DockMode;
  /** 도크 한 줄 상태 문구(옛 화면의 setFloatState 텍스트). */
  stateText: string;
  stateDetail: string | null;
  tone: Tone | null;
  ring: "spin" | "fill" | null;
  ringRatio: number;
  isRecording: boolean;
  recordingInputKind: RecordingInputKind | null;
  systemAudioFeedback: SystemAudioFeedback | null;
  nativeSystemAudio: NativeSystemAudioState | null;
  nativeInterruption: string;
  nativeLoginWarning: string;
  nativeUploadWarning: NativeSegmentUploadStateEvent | null;
  nativeAudioWarning: string;
  isStarting: boolean;
  /** 녹음 중 마이크 이상(mic-silence.ts)과 그 경고 문구. */
  micProblem: MicProblem;
  micText: string;
  /** 화면 켜 두기(wake lock)를 쓰지 못해 화면이 꺼지면 녹음이 멈출 수 있을 때 참. */
  wakeUnsupported: boolean;
  /** 이 기기(IndexedDB)에 조각을 보관하지 못하고 있다: 창이 닫히거나 화면이 꺼지면 아직 안 보낸 음성을 잃을 수 있다. */
  storeFailed: boolean;
  /** 마이크가 끊겼다 이어졌거나 복구하지 못해 마쳤다는 안내. 다음 녹음을 시작하면 지운다. */
  recNotice: string;
  held: { key: string; sid: string | null; backupOf: string | null; sending: boolean } | null;
  cancelAsk: boolean;
  discardBlocked: boolean;
  creating: boolean;
  elapsedSec: number;
  /** Prototype pause: true while the recorder is paused, with the wall-clock ms (this device) it started. */
  paused: boolean;
  pausedSince: number | null;
  jobActive: boolean;
  /** 현재 잡 단계(옛 화면의 currentJobStage)와 짧은 표시 문구(STAGE_META.text). */
  stage: string;
  stageText: string;
  /** 이번 진행이 시작된 시각(이 기기 시계 ms). 도크·머리글의 경과 시간용. */
  jobStartedAt: number | null;
  /** 지금 단계(전사)의 실제 진행. 서버가 센 값이 있을 때만. */
  jobProgress: { done: number; total: number } | null;
  /** 녹음 시작 버튼 상태(옛 화면의 el.recStart). hasRecorded 뒤 "새 녹음 시작". */
  recStartDisabled: boolean;
  recStartLabel: string;
  /** 중지 버튼. */
  recStopDisabled: boolean;
  recStopLabel: string;
  recStopTitle: string;
  /** 마침 뒤 중지 버튼 자리를 '입력 다시 저장하고 만들기'·'선택대로 회의록 만들기'로 쓸 때 참. 녹음 중이 아니어도 버튼을 그린다. */
  recStopFixup: boolean;
  /** 올리기 버튼 상태기계(옛 화면의 UPLOAD_BTN_LABEL + fixup + 잠금). */
  uploadDisabled: boolean;
  uploadLabel: string;
  uploadTitle: string;
  /** 고른 음성 파일 표시(옛 화면의 #mtg-filename). 없으면 null. */
  fileName: string | null;
  selectedFile: File | null;
  /** 녹음 전에 고친 회의일(YYYY-MM-DD). 비면 녹음 시작 날짜를 쓴다. 시작할 때 비운다. */
  meetingDate: string;
  uploadDate: string;
  uploadDateLocked: boolean;
  /** Source of the task that owns the dock, separate from the next selected file. */
  audioSource: "upload" | "recording" | null;
  /** 짧은 녹음 게이트에 걸린 길이(초)와 분기(옛 화면의 pendingShortDuration·showUploadShortGate). */
  shortDurationSec: number;
  shortOrigin: "recording" | "upload";
  /** 현재 녹음·작성 대상 세션(옛 화면의 recordingSid). localStorage와 함께 관리. */
  recordingSid: string | null;
  recordingSourceSid: string | null;
  /** 「+ 새 회의」로 서버에 만든 이 기기의 준비 중 회의(#228 C). 녹음·올리기가 넘겨받으면 비운다. prepared.ts가 관리. */
  preparedSid: string | null;
  /** 이 기기가 함께 녹음하는 회의(#314). 녹음은 그 회의의 예비 녹음이고 메모는 그 회의 노트에 쓴다. */
  backupOf: string | null;
  /** 파일 올리기 모드(옛 화면의 uploadMode). 메모 시간 출처가 "none"이 된다. */
  uploadMode: boolean;
  /** 한 번이라도 녹음했는지(옛 화면의 hasRecorded). 이후 메모는 "회의 후". */
  hasRecorded: boolean;
  /** MediaRecorder 시작 실측 시각(옛 화면의 recStartWall). 메모 audioSec 기준. */
  recStartWall: number;
  /** 짧은 녹음 화면 게이트 초(옛 화면의 shortConfirmSec, 기본 60, profile-options로 덮어씀). */
  shortConfirmSec: number;
}

/** 옛 화면의 setFloatState: 도크 한 줄 문구+링+점을 함께 바꾼다. */
export function setFloatState(text: string, opts?: { ring?: "spin" | "fill" | null; tone?: Tone | null; ratio?: number; detail?: string | null }) {
  flowStore.set({
    stateText: text,
    stateDetail: opts?.detail ?? null,
    ring: opts?.ring ?? null,
    tone: opts?.tone ?? null,
    ringRatio: opts?.ratio ?? 0,
  });
}

export const flowStore = createStore<FlowState>({
  mode: "idle",
  stateText: "녹음을 시작하거나 녹음 파일을 선택하세요.",
  stateDetail: null,
  tone: null,
  ring: null,
  ringRatio: 0,
  isRecording: false,
  recordingInputKind: null,
  systemAudioFeedback: null,
  nativeSystemAudio: null,
  nativeInterruption: "",
  nativeLoginWarning: "",
  nativeUploadWarning: null,
  nativeAudioWarning: "",
  isStarting: false,
  micProblem: null,
  micText: "",
  wakeUnsupported: false,
  storeFailed: false,
  recNotice: "",
  held: null,
  cancelAsk: false,
  discardBlocked: false,
  creating: false,
  elapsedSec: 0,
  paused: false,
  pausedSince: null,
  jobActive: false,
  stage: "",
  stageText: "",
  jobStartedAt: null,
  jobProgress: null,
  recStartDisabled: false,
  recStartLabel: "녹음 시작",
  recStopDisabled: true,
  recStopLabel: "마치기",
  recStopTitle: "",
  recStopFixup: false,
  uploadDisabled: true,
  uploadLabel: "회의록 만들기",
  uploadTitle: "",
  fileName: null,
  selectedFile: null,
  meetingDate: "",
  uploadDate: "",
  uploadDateLocked: false,
  audioSource: null,
  shortDurationSec: 0,
  shortOrigin: "recording",
  recordingSid: null,
  recordingSourceSid: null,
  preparedSid: null,
  backupOf: null,
  uploadMode: false,
  hasRecorded: false,
  recStartWall: 0,
  shortConfirmSec: 60,
});
