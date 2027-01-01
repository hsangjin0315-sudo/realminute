import { outsideLabel, useSend } from "../note/press.ts";
import { noteStore } from "../note/note-store.ts";
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { Circle, Keyboard, Mic as MicIcon, Pause, Square } from "lucide-react";
import { motion, useReducedMotion } from "motion/react";
import { fmtTimer, fmtElapsed } from "../../lib/format.ts";
import { audioStepLabels } from "../../ui/progress-donut-core.ts";
import { audioStepIndex } from "../../lib/policy.ts";
import { pendingAfterStopText, pendingStore, recordingStepProgress } from "./pending-audio.ts";
import { useStore } from "../../lib/store.ts";
import { useTick } from "../../lib/use-tick.ts";
import { reg } from "../../registry.ts";
import { cn } from "../../lib/cn.ts";
import { liveStore } from "../../lib/live.ts";
import { recordingStateLabel, type DockJoin } from "../../lib/recording-join.ts";
import { DeviceNotices } from "./DeviceNotices.tsx";
import { Button } from "../../ui/button.tsx";
import { AudioSteps } from "../../ui/audio-steps.tsx";
import { ProgressDonut } from "../../ui/progress-donut.tsx";
import { Dot, ProgressRing } from "../../ui/status.tsx";
import { EnvelopeRecordButton, LevelMeter } from "./LevelMeter.tsx";
import { MicSheet, useMics } from "./MicPicker.tsx";
import { macSystemAudio } from "./mic.ts";
import { UploadMenu } from "./UploadMenu.tsx";
import { RecWarnings } from "./RecStatusBar.tsx";
import { config } from "../../lib/config.ts";
import { DeveloperCounts } from "../past/DeveloperDialog.tsx";
import { SelectedAudio } from "./SelectedAudio.tsx";
import { AudioDrop } from "./AudioDrop.tsx";
import { SpeechLanguagePicker } from "../../ui/SpeechLanguagePicker.tsx";
import { recSetupStore, setRecSetup } from "./rec-setup.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import {
  cancelCurrentJob, cancelRecording, device, discardUploadFile, keepUploadFile,
  nativeRecordingActive, onFileChosen, onShortDiscard, onShortKeep, onShortGateMake,
  pauseRecording, recordingAuthorModel, resumeRecording, startRecording, stopRecording, uploadAndMake,
} from "./flow.ts";
import { flowStore, recStopDisplayLabel, type DockMode } from "./flow-store.ts";
import { keyboardInset, keyboardOpen, dockStatusLineShown, LONG_PAUSE_MS, shortSaveText, statusBarModel } from "./note-view.ts";
import { deviceNotices, noticeFor, sendingBehind } from "./device-notices.ts";
import { TemporaryIdField } from "./TemporaryIdField.tsx";
import { noticesOnPage } from "../note/device.ts";
import { pastStore } from "../past/past-store.ts";
import { useDesktop } from "../workspace/review-ui.ts";
import { SHORT_RECORDING_WARNING, ShortRecordingActions } from "./ShortRecordingActions.tsx";

const GOTO_LABEL: Partial<Record<DockMode, string>> = {
  "need-answer": "답변하기",
  done: "결과 보기",
  working: "대화 보기",
  error: "대화 보기",
};

/** 아무 일도 없을 때의 안내. 버튼 이름을 되풀이하므로 막대에 따로 보이지 않는다. */
export const IDLE_HINTS = new Set([
  "녹음을 시작하거나 녹음 파일을 선택하세요.",
  "새 파일을 선택하거나 녹음을 시작하세요. 이전 회의의 질문은 목록에서 그 회의를 열어 나중에 답할 수 있습니다.",
]);

/** 이 기기가 맡은 회의의 노트로 간다. */
function gotoWorkspace() {
  const sid = flowStore.get().recordingSid ?? flowStore.get().backupOf;
  if (sid) void reg.past?.openDetail(sid);
}


/** 막대 높이(폰에서 아래 여백으로 쓴다)와 화면 키보드가 가린 높이를 잰다. */
function useDockMetrics(ref: React.RefObject<HTMLDivElement | null>) {
  const [height, setHeight] = useState(0);
  const [kb, setKb] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setHeight(Math.round(el.getBoundingClientRect().height));
    measure();
    const ro = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    return () => ro?.disconnect();
  }, [ref]);
  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    const update = () => setKb(keyboardInset(window.innerHeight, vv));
    update();
    vv.addEventListener("resize", update);
    vv.addEventListener("scroll", update);
    return () => { vv.removeEventListener("resize", update); vv.removeEventListener("scroll", update); };
  }, []);
  // 글자를 치는 줄이 막대 밑으로 들어가지 않게 브라우저의 자동 스크롤 여백을 맞춘다.
  useEffect(() => {
    const root = document.documentElement;
    root.style.scrollPaddingBottom = `${height + 8}px`;
    return () => { root.style.scrollPaddingBottom = ""; };
  }, [height]);
  useEffect(() => {
    const root = document.documentElement;
    root.style.setProperty("--recorder-bottom", `${height + kb}px`);
    return () => { root.style.removeProperty("--recorder-bottom"); };
  }, [height, kb]);
  return { height, kb };
}

/** 글자 칸(메모·제목)에 커서가 있고 화면 키보드가 올라와 보이는 높이가 줄었는지. 폰에서만 참이 된다. */
function useKeyboardOpen(): boolean {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const check = () => {
      const a = document.activeElement as HTMLElement | null;
      const text = !!a && (a.tagName === "TEXTAREA" || (a.tagName === "INPUT" && !["checkbox", "radio", "file", "button"].includes((a as HTMLInputElement).type)) || a.isContentEditable);
      const vv = window.visualViewport;
      const visible = Math.min(vv?.height ?? window.innerHeight, window.innerHeight);
      setOpen(keyboardOpen({
        textFocused: text && !a?.closest("[data-sheet]"),
        visibleHeight: visible,
        screenHeight: Math.max(window.screen.width, window.screen.height),
        phone: window.matchMedia("(max-width: 1023px) and (pointer: coarse)").matches,
      }));
    };
    const later = () => window.setTimeout(check, 0);
    check();
    document.addEventListener("focusin", check);
    document.addEventListener("focusout", later);
    window.addEventListener("resize", check);
    window.visualViewport?.addEventListener("resize", check);
    return () => {
      document.removeEventListener("focusin", check);
      document.removeEventListener("focusout", later);
      window.removeEventListener("resize", check);
      window.visualViewport?.removeEventListener("resize", check);
    };
  }, []);
  return open;
}

/** 아이콘만 있는 둥근 버튼. 크기가 역할을 가른다: 가운데 큰 것(64px)이 으뜸, 양옆 작은 것(44px)은 곁가지. */
const ROUND = "inline-flex shrink-0 cursor-pointer items-center justify-center rounded-full transition-colors select-none disabled:pointer-events-none disabled:opacity-45";
const SIDE = cn(ROUND, "size-11 border border-line-strong bg-raised text-fg shadow-xs hover:bg-hover [&_svg]:size-5");

export function InputButton({ alert, onClick, disabled, className, expanded }: {
  alert: boolean; onClick: (el: HTMLButtonElement) => void; disabled?: boolean; className?: string; expanded: boolean;
}) {
  const label = "녹음 입력 고르기";
  const reduced = useReducedMotion();
  return (
    <button type="button" aria-label={alert ? `${label} · 시스템 소리 확인 필요` : label} title={label} data-mic-trigger
      aria-haspopup="dialog" aria-expanded={expanded}
      className={cn(SIDE, "relative", className)} disabled={disabled} onClick={(e) => onClick(e.currentTarget)}>
      <motion.span className="grid place-items-center" initial={false}
        animate={{ rotate: expanded && !reduced ? -12 : 0 }}
        transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 320, damping: 20 }}>
        <MicIcon aria-hidden />
      </motion.span>
      {alert ? <Dot tone="danger" className="absolute top-1 right-1 size-2" /> : null}
    </button>
  );
}

/** 녹음 중 하단 유닛: 경고 줄(있을 때) + 1줄 상태 + 2줄 조작. 키보드가 올라오면 한 줄로 접힌다. */
const CHRONIC_PENDING_MS = 2500;

function useChronicPending(active: boolean, owner: string | null): boolean {
  const [chronic, setChronic] = useState(false);
  useEffect(() => {
    setChronic(false);
    if (!active) return;
    const id = window.setTimeout(() => setChronic(true), CHRONIC_PENDING_MS);
    return () => window.clearTimeout(id);
  }, [active, owner]);
  return chronic;
}

function DockSpeechLanguage() {
  const rec = useStore(recSetupStore);
  return (
    <div className="min-w-0">
      <span id="dock-speech-lang-label" className="sr-only">대화 언어</span>
      <SpeechLanguagePicker
        id="dock-speech-lang"
        labelledBy="dock-speech-lang-label"
        value={rec.speechLanguage}
        onChange={(speechLanguage) => setRecSetup({ speechLanguage })}
        compact
      />
    </div>
  );
}


function RecordingUnit({ f, label, collapsed, onMic, micOpen }: {
  f: ReturnType<typeof flowStore.get>; label: string; collapsed: boolean; onMic: (el: HTMLButtonElement) => void; micOpen: boolean;
}) {
  const pending = useStore(pendingStore);
  const offline = useStore(liveStore, (s) => s.link === "net" || s.link === "down");
  const notices = useStore(deviceNotices).items;
  const behind = !offline && sendingBehind(notices);
  const m = statusBarModel({ ...f, pendingSec: offline ? null : pending.pendingSec, sendingBehind: behind });
  const paused = f.paused;
  const inputAlert = f.systemAudioFeedback?.kind === "fault" || f.systemAudioFeedback?.kind === "no-signal"
    || (!paused && f.systemAudioFeedback?.kind === "silent");
  const now = useTick(paused);
  const appSound = getNativeBridge()?.knows("systemAudioRecording") ?? false;
  const longPause = paused && f.pausedSince != null && now - f.pausedSince >= LONG_PAUSE_MS;
  const SaveText = shortSaveText(m.save.tone);
  const pendingKnown = !offline && pending.pendingSec != null;
  const saveShown = pendingKnown ? m.save.text : SaveText;
  const pendingActive = (pending.pendingSec ?? 0) > 0;
  const chronic = useChronicPending(pendingActive, pending.owner);
  const showSave = m.save.tone === "warn" || (m.save.tone === "progress" && (pendingKnown ? chronic : behind));
  const smallTime = <span className="font-mono text-(length:--rm-size-body) font-medium tabular-nums" aria-label="녹음 시간">{fmtTimer(f.elapsedSec)}</span>;
  const dot = <Dot tone={paused ? "neutral" : "rec"} pulse={!paused} className="size-2 motion-safe:transition-colors motion-safe:duration-150" />;
  const meterTransition = "motion-safe:[&>span]:transition-colors motion-safe:[&>span]:duration-150";
  const collapsedToggle = (
    <button
      type="button"
      aria-label={paused ? "다시 녹음" : "일시정지"}
      title={paused ? "다시 녹음" : "일시정지"}
      onPointerDown={(e) => e.preventDefault()}
      onClick={() => (paused ? resumeRecording() : pauseRecording())}
      className={cn(ROUND, "size-11 [&_svg]:size-5", paused ? "bg-rec text-white hover:bg-rec/90" : "bg-inverse text-inverse-fg hover:bg-inverse/85")}
    >
      {paused
        ? <Circle fill="currentColor" strokeWidth={0} className="motion-safe:animate-in-pop" />
        : <Pause fill="currentColor" className="motion-safe:animate-in-pop" />}
    </button>
  );
  if (getNativeBridge()?.localRecording) {
    return (
      <>
        <RecWarnings messages={m.messages.filter((message) => message.key !== "notice")} />
        <div role="status" className="flex items-center justify-center gap-2">{dot}{smallTime}{f.recNotice}</div>
      </>
    );
  }
  if (collapsed) {
    return (
      <>
        <RecWarnings messages={m.messages} />
        <div className={cn("flex items-center gap-2.5", paused && "text-fg-muted")} data-unit="collapsed">
          {dot}
          {smallTime}
          <LevelMeter bars={8} idle={paused} className={meterTransition} />
          <span className="ml-auto flex items-center gap-1.5">
            {f.recordingInputKind === "system" ? <InputButton alert={inputAlert} onClick={onMic} expanded={micOpen} /> : null}
            {nativeRecordingActive ? label : collapsedToggle}
            <button type="button" aria-label="키보드 닫기" title="키보드 닫기" className={SIDE} onClick={() => (document.activeElement as HTMLElement | null)?.blur()}>
              <Keyboard />
            </button>
          </span>
        </div>
      </>
    );
  }
  return (
    <>
      <RecWarnings messages={m.messages} />
      {appSound ? (
        <div className="flex justify-center pb-1">
          <Button variant="secondary" size="sm" className="max-sm:h-11" disabled={f.nativeSystemAudio === "picking"}
            onClick={() => void getNativeBridge()?.setSystemAudio(f.nativeSystemAudio !== "active")}>
            {f.nativeSystemAudio === "active" ? "시스템 소리 끄기" : f.nativeSystemAudio === "stopped" ? "시스템 소리 다시 켜기" : "시스템 소리 켜기"}
          </Button>
        </div>
      ) : null}
      {config.developer && f.recordingSid ? <DeveloperCounts sid={f.recordingSid} /> : null}
      {f.backupOf || showSave ? (
        <div className={cn("flex items-center gap-2 pb-1 text-(length:--rm-size-label)", paused && "text-fg-muted")} data-unit="status" data-paused={paused || undefined}>
          {f.backupOf ? <span aria-hidden className="min-w-0 truncate font-semibold text-fg">{label}</span> : null}
          <span
            role="status"
            aria-live={m.save.tone === "warn" ? "polite" : "off"}
            title={m.save.text}
            className={cn("ml-auto", m.save.tone === "warn" ? "font-medium text-fg" : "text-fg-muted")}
          >
            {saveShown}
          </span>
        </div>
      ) : (
        <span role="status" aria-live="off" className="sr-only">{saveShown}</span>
      )}
      {longPause && f.pausedSince != null ? (
        <p role="status" className="pb-1 text-center text-(length:--rm-size-label) text-fg-muted">{Math.floor((now - f.pausedSince) / 60000)}분째 일시정지 중입니다</p>
      ) : null}
      <div className="mx-auto grid max-w-[640px] grid-cols-[minmax(44px,1fr)_auto] min-[480px]:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 sm:gap-3 py-1" data-unit="single-row" data-paused={paused || undefined}>
        <div className="min-w-0 min-[480px]:justify-self-end"><DockSpeechLanguage /></div>
        <div className="flex items-center justify-center gap-3 sm:gap-5">
          <InputButton alert={inputAlert} onClick={onMic} expanded={micOpen} />
          {nativeRecordingActive ? (
            <span className="flex flex-col items-center gap-1">
              <span className="flex items-center gap-2">{dot}{label}</span>
              {smallTime}
            </span>
          ) : (
            <EnvelopeRecordButton
              phase={paused ? "paused" : "recording"}
              elapsedSec={f.elapsedSec}
              onAction={() => (paused ? resumeRecording() : pauseRecording())}
            />
          )}
          <UploadMenu recording triggerClassName={SIDE} />
        </div>
      </div>
    </>
  );
}

export function RecorderDock({ join }: { join: DockJoin | null }) {
  const f = useStore(flowStore);
  const { sessions: liveSessions, link } = useStore(liveStore);
  const offline = link === "net" || link === "down";
  const pending = useStore(pendingStore);
  const { items } = useStore(deviceNotices);
  const desktop = useDesktop();
  const { mobileView, viewSid } = useStore(pastStore);
  const otherJob = !!f.recordingSid && f.recordingSid !== viewSid && ["working", "need-answer", "done"].includes(f.mode);
  const fileRef = useRef<HTMLInputElement>(null);
  const barRef = useRef<HTMLDivElement>(null);
  const { height, kb } = useDockMetrics(barRef);
  const kbOpen = useKeyboardOpen();
  const [micAsk, setMicAsk] = useState(false);
  const [micOpener, setMicOpener] = useState<HTMLElement | null>(null);
  const openMicSheet = (el: HTMLButtonElement) => {
    if (micAsk) { setMicAsk(false); return; }
    setMicOpener(el);
    setMicAsk(true);
  };
  const [audioDropOpen, setAudioDropOpen] = useState(false);
  const now = useTick(!otherJob && f.jobActive && f.jobStartedAt != null);
  const mics = useMics(!f.isRecording || micAsk);

  const canCancelJob = !otherJob && f.jobActive && f.mode !== "short-gate";
  const gotoLabel = !otherJob && (f.recordingSid || f.backupOf) && f.mode !== "uploading" ? GOTO_LABEL[f.mode] : undefined;
  const showSteps = f.mode === "uploading" || f.mode === "working" || f.mode === "need-answer" || f.mode === "done";
  const elapsed = f.jobActive && f.jobStartedAt != null && f.mode === "working" ? fmtElapsed((now - f.jobStartedAt) / 1000) : "";
  const step = audioStepIndex(f.mode === "uploading" ? "uploading" : f.stage);
  const pendingProgress = offline ? null : recordingStepProgress(f.audioSource, step, pending.producedSec, pending.pendingSec);
  const stepProgress = pendingProgress
    ?? (f.mode === "uploading"
      ? (f.ring === "fill" ? { done: Math.round(f.ringRatio * 100), total: 100 } : null)
      : f.mode === "working" && f.stage === "running" ? f.jobProgress : null);
  const dockNotice = !noticesOnPage({ dock: true, desktop, mobileView }) && noticeFor(items, pending.owner);
  const afterStopText = offline || dockNotice ? null : pendingAfterStopText({
    isRecording: f.isRecording,
    audioSource: f.audioSource,
    owner: pending.owner,
    producedSec: pending.producedSec,
    pendingSec: pending.pendingSec,
  });
  const afterStopShown = afterStopText === "보낼 음성 없음 · 모두 보냄" ? "모두 보냄" : afterStopText;
  // 짧은 녹음 게이트 3버튼의 분기 조건이 같다(올리기 경로 vs 녹음 경로).
  const up = f.shortOrigin === "upload";
  const noteAuthor = useStore(noteStore, () => recordingAuthorModel());
  const send = useSend(null, noteAuthor);
  const uploadText = send.noAi && f.uploadLabel === "회의록 만들기" ? "녹취록 만들기" : f.uploadLabel;
  const stopLabel = f.recStopFixup ? send.label(recStopDisplayLabel(f.recStopLabel)) : recStopDisplayLabel(f.recStopLabel);
  const audioFault = f.systemAudioFeedback?.kind === "fault" ? f.systemAudioFeedback : null;
  const systemSelected = f.isRecording ? f.recordingInputKind === "system" : mics.current.input.kind === "system";
  const audioFeedback = systemSelected ? f.systemAudioFeedback : null;
  const inputAlert = audioFeedback?.kind === "fault" || audioFeedback?.kind === "no-signal";
  const showStatusLine = dockStatusLineShown({
    isRecording: f.isRecording, isStarting: f.isStarting, stateText: f.stateText,
    ring: f.ring, tone: f.tone, idleHint: IDLE_HINTS.has(f.stateText),
    audioFaultMessage: macSystemAudio() && systemSelected && !micAsk ? undefined : audioFault?.message,
  });
  const style = { "--kb": `${kb}px`, paddingBottom: kb > 0 ? 0 : "env(safe-area-inset-bottom)" } as CSSProperties;
  // 녹음 전·마친 뒤 같은 유닛(1줄 「녹음 전」+마이크 이름, 2줄 마이크·녹음 시작·파일 올리기).
  const preparing = !f.isRecording && f.mode !== "short-gate";
  const noticeShown = f.recNotice === audioFault?.message
    || (getNativeBridge()?.localRecording && showStatusLine && !otherJob && f.recNotice === f.stateText);
  const prepWarnings = !f.isRecording
    ? statusBarModel({ ...f, recNotice: noticeShown ? "" : f.recNotice }).messages
    : [];
  const dev = device();
  const finishing = dev.at !== "none" && dev.phase === "finishing";
  const audioTransfer = f.audioSource === "upload" && f.mode === "uploading";
  const audioAccepted = f.audioSource === "upload" && (f.uploadDateLocked
    || (!f.selectedFile && (f.jobActive || f.stateText.startsWith("서버가 파일을 받았습니다."))));
  const canChooseAudio = preparing && !finishing && !f.isStarting && !audioTransfer
    && !(f.selectedFile && (f.uploadDisabled || f.uploadDateLocked));
  const audioProgress = audioTransfer && !audioAccepted
    ? { ratio: f.ring === "fill" ? f.ringRatio : null }
    : null;
  const chooseAudio = (file: File) => {
    const current = flowStore.get();
    if (!canChooseAudio || current.isRecording || current.isStarting) return false;
    onFileChosen(file);
    return flowStore.get().selectedFile === file;
  };
  useEffect(() => {
    if (f.isRecording) setAudioDropOpen(false);
  }, [f.isRecording]);
  const startLabel = join && !f.isStarting ? "함께 녹음" : f.recStartLabel;
  const recAnnounce = f.isRecording
    ? recordingStateLabel({ paused: f.paused, backupOf: f.backupOf, ownerName: liveSessions[f.backupOf ?? ""]?.owner_name })
    : "";

  return (
    <>
      {/* 폰에서는 막대가 떠 있으므로 같은 높이만큼 내용 아래를 비워 가리지 않게 한다. */}
      <div aria-hidden className="lg:hidden" style={{ height }} />
      <div
        ref={barRef}
        role="region"
        aria-label="녹음·올리기·진행 상태"
        data-mode={f.mode}
        style={style}
        className="fixed inset-x-0 bottom-[var(--kb)] z-40 overscroll-none border-t border-line bg-raised shadow-pop lg:sticky lg:bottom-0 lg:shadow-none"
      >
        <div className="mx-auto w-full max-w-[880px] px-4 py-2 sm:px-6">
          <span role="status" className="sr-only">{recAnnounce}</span>
          <DeviceNotices />
          {showStatusLine && !otherJob ? (
            <div className="pb-2 text-(length:--rm-size-control) leading-relaxed">
              <div className="flex items-start gap-2.5">
                {f.ring && !showSteps ? (
                  <ProgressRing mode={f.ring} ratio={f.ringRatio} className="mt-0.5" />
                ) : f.tone ? (
                  <Dot tone={f.tone} className="mt-[7px]" />
                ) : (
                  <Dot tone="neutral" className="mt-[7px]" />
                )}
                <p role="status" aria-live="polite" className="min-w-0 flex-1 text-fg">{f.stateText}</p>
                {elapsed ? <span aria-hidden className="shrink-0 font-mono text-(length:--rm-size-label) tabular-nums text-fg-muted">{elapsed}</span> : null}
              </div>
              {f.stateDetail ? (
                <details className="mt-1 pl-7 text-(length:--rm-size-label) text-fg-muted">
                  <summary className="cursor-pointer">자세히</summary>
                  <p className="break-words">{f.stateDetail}</p>
                </details>
              ) : null}
            </div>
          ) : null}
          {showSteps && !otherJob ? (
            <div className="flex items-center gap-3 pb-2">
              <ProgressDonut labels={audioStepLabels(f.audioSource)} step={step} progress={stepProgress} paused={f.mode === "need-answer"} size={36} center={false} />
              <AudioSteps source={f.audioSource} step={step} paused={f.mode === "need-answer"} className="min-w-0 flex-1 text-(length:--rm-size-label)" />
            </div>
          ) : null}
          {afterStopShown && !otherJob ? (
            <p role="status" aria-live="polite" className="pb-2 text-(length:--rm-size-label) text-fg-muted">{afterStopShown}</p>
          ) : null}
          <RecWarnings messages={prepWarnings} />
          {f.mode === "short-gate" ? (
            <div className="flex items-center gap-3 pb-2">
              <span className="font-mono text-(length:--rm-size-timer) font-medium tabular-nums tracking-tight">{fmtTimer(f.elapsedSec)}</span>
              {inputAlert ? <InputButton alert onClick={openMicSheet} expanded={micAsk} className="ml-auto" /> : null}
            </div>
          ) : null}
          {f.mode === "short-gate" ? (
            <div role="group" aria-label={up ? "짧은 파일 확인" : "짧은 녹음 확인"} className="flex flex-wrap gap-2">
              <p className="w-full text-(length:--rm-size-control) text-fg-muted">{SHORT_RECORDING_WARNING}</p>
              <ShortRecordingActions upload={up}
                keepLabel={up ? "나중에 만들기" : "녹음만 보관"}
                discardLabel={up ? "선택 취소" : "삭제"}
                onMake={() => void onShortGateMake()}
                onKeep={() => { up ? keepUploadFile() : onShortKeep(); }}
                onDiscard={() => { up ? discardUploadFile() : onShortDiscard(); }} />
            </div>
          ) : null}
          {f.isRecording ? (
            <RecordingUnit f={f} label={recAnnounce} collapsed={kbOpen} onMic={openMicSheet} micOpen={micAsk} />
          ) : (
            <>
              {(f.isRecording || f.recStopFixup) || (preparing && (f.fileName || f.uploadLabel !== "회의록 만들기")) || canCancelJob || gotoLabel ? (
                <div className="flex flex-wrap items-center gap-2 pb-2">
                  {f.isRecording || f.recStopFixup ? (
                    <Button
                      variant="primary"
                      className="h-11 flex-1 lg:h-8 lg:flex-none"
                      disabled={f.recStopDisabled}
                      title={f.recStopTitle || undefined}
                      onClick={() => void stopRecording(true)}
                    >
                      <Square />
                      {stopLabel}
                    </Button>
                  ) : null}
                  {preparing && (f.fileName || f.uploadLabel !== "회의록 만들기") ? (
                    <Button
                      variant="primary"
                      className="h-11 flex-1 lg:h-8 lg:flex-none"
                      disabled={f.uploadDisabled}
                      title={f.uploadTitle || undefined}
                      onClick={() => void uploadAndMake()}
                    >
                      {f.uploadDisabled ? uploadText : send.label(uploadText)}
                    </Button>
                  ) : null}
                  {canCancelJob ? (
                    <Button variant="danger" className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={cancelCurrentJob}>회의록 작업 취소</Button>
                  ) : null}
                  {gotoLabel ? (
                    <Button variant="secondary" className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={gotoWorkspace}>{gotoLabel}</Button>
                  ) : null}
                </div>
              ) : null}
              {preparing ? (
                <>
                  {audioDropOpen ? (
                    <AudioDrop
                      file={f.selectedFile} accepted={audioAccepted} progress={audioProgress} disabled={!canChooseAudio}
                      onChoose={() => fileRef.current?.click()} onDrop={chooseAudio} onClose={() => setAudioDropOpen(false)}
                    />
                  ) : null}
                  <SelectedAudio />
                  <TemporaryIdField />
                  {f.isStarting || join?.status ? (
                    <p role="status" className="pb-1 text-center text-(length:--rm-size-label) font-medium text-fg-muted">
                      {f.isStarting ? "녹음 준비 중…" : join?.status}
                    </p>
                  ) : null}
                  {send.record?.length && !f.isStarting ? (
                    <p className="text-center text-(length:--rm-size-label) text-fg-muted">{outsideLabel(startLabel, send.record)}</p>
                  ) : null}
                  <div className="mx-auto grid max-w-[640px] grid-cols-[minmax(44px,1fr)_auto] min-[480px]:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 sm:gap-3 py-1" data-unit="single-row">
                    <div className="min-w-0 min-[480px]:justify-self-end"><DockSpeechLanguage /></div>
                    <div className="flex items-center justify-center gap-3 sm:gap-5">
                      <InputButton alert={inputAlert} disabled={f.recStartDisabled && !inputAlert} onClick={openMicSheet} expanded={micAsk} />
                      <EnvelopeRecordButton
                        phase="idle"
                        elapsedSec={0}
                        startLabel={outsideLabel(startLabel, send.record)}
                        recordStartAttr
                        disabled={f.recStartDisabled}
                        onAction={() => void startRecording(join?.sid)}
                      />
                      {f.isStarting ? (
                        <button
                          type="button"
                          aria-label="녹음 시작 취소"
                          title="녹음 시작 취소"
                          className={SIDE}
                          onClick={() => void cancelRecording()}
                        >
                          <Square />
                        </button>
                      ) : finishing ? <span className="size-11" /> : (
                        <UploadMenu
                          recording={false}
                          onAudioFile={canChooseAudio ? () => setAudioDropOpen(true) : undefined}
                          triggerClassName={SIDE}
                          disabled={f.selectedFile != null && f.uploadDisabled}
                        />
                      )}
                    </div>
                  </div>
                </>
              ) : null}
              <input
                ref={fileRef}
                type="file"
                id="mtg-file"
                aria-label="녹음 파일 선택"
                accept="audio/*,.webm,.ogg,.wav,.m4a,.mp3,.mp4,.flac,.aac,.opus"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) onFileChosen(file);
                  e.target.value = "";
                }}
              />
            </>
          )}
        </div>
      </div>
      <MicSheet open={micAsk} onOpenChange={setMicAsk} opener={micOpener} recording={f.recordingInputKind} mics={mics}
        feedback={audioFeedback} shortGate={f.mode === "short-gate"} retryDisabled={f.recStartDisabled}
        onShareAgain={audioFeedback?.kind === "fault" ? () => void startRecording(audioFeedback.alongWith, { kind: "system" }) : undefined} />
    </>
  );
}
