import { useEffect, useRef, useState } from "react";
import { Button } from "../../ui/button.tsx";
import { RecorderPopover } from "./RecorderPopover.tsx";
import { LevelMeter } from "./LevelMeter.tsx";
import { recoverRecorder } from "./flow.ts";
import type { SystemAudioFeedback } from "./flow-store.ts";
import { systemSilentText } from "./mic-silence.ts";
import { listMics, macSystemAudio, pickedInput, setPickedInput, systemAudioAvailable, systemAudioLabel, systemAudioUnsupported, type MicDevice, type RecordingInput, type RecordingInputKind } from "./mic.ts";

function inputKey(input: RecordingInput): string {
  return input.kind === "system" ? "system" : `mic:${input.deviceId}`;
}

export function useMics(active: boolean) {
  const [mics, setMics] = useState<MicDevice[]>([]);
  const [picked, setPicked] = useState(pickedInput);
  useEffect(() => {
    if (!active) return;
    let alive = true;
    setPicked(pickedInput());
    const load = () => void listMics().then((m) => { if (alive) setMics(m); });
    load();
    const md = navigator.mediaDevices;
    md?.addEventListener?.("devicechange", load);
    return () => { alive = false; md?.removeEventListener?.("devicechange", load); };
  }, [active]);
  const named = mics.filter((m) => m.label);
  const defaultMic = { input: { kind: "mic", deviceId: "" } satisfies RecordingInput, label: "기본 마이크" };
  const rows: Array<{ input: RecordingInput; label: string }> = [
    defaultMic,
    ...named.map((m) => ({ input: { kind: "mic", deviceId: m.deviceId } satisfies RecordingInput, label: m.label })),
    { input: { kind: "system" }, label: systemAudioLabel() },
  ];
  const current = rows.find((row) => inputKey(row.input) === inputKey(picked)) ?? defaultMic;
  const select = (input: RecordingInput) => {
    setPickedInput(input);
    setPicked(input);
  };
  return { rows, current, select };
}

export function MicSheet({ open, onOpenChange, opener, recording, mics, feedback, shortGate, retryDisabled, onShareAgain }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  opener: HTMLElement | null;
  recording: RecordingInputKind | null;
  mics: ReturnType<typeof useMics>;
  feedback: SystemAudioFeedback | null;
  shortGate: boolean;
  retryDisabled: boolean;
  onShareAgain?: () => void;
}) {
  const { rows, current, select } = mics;
  const canShareSound = systemAudioAvailable();
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const currentKey = inputKey(current.input);
  const close = (focusOpener: boolean) => {
    onOpenChange(false);
    if (focusOpener && opener?.isConnected) opener.focus({ preventScroll: true });
  };
  const apply = (input: RecordingInput) => {
    close(true);
    if (inputKey(input) === currentKey) return;
    select(input);
    if (recording) void recoverRecorder("mic-change");
  };
  useEffect(() => {
    if (!open) return;
    const order = rowsRef.current.map((_, i) => i).filter((i) => !optionRefs.current[i]?.disabled);
    if (!order.length) return;
    const at = rowsRef.current.findIndex((r) => inputKey(r.input) === currentKey);
    optionRefs.current[order.includes(at) ? at : order[0]]?.focus({ preventScroll: true });
  }, [open, currentKey]);
  const enabled = () => rows.map((_, i) => i).filter((i) => !optionRefs.current[i]?.disabled);
  const move = (from: number, step: number) => {
    const order = enabled();
    if (!order.length) return;
    const at = order.indexOf(from);
    const next = order[((at < 0 ? 0 : at) + step + order.length) % order.length];
    optionRefs.current[next]?.focus();
  };
  const edge = (last: boolean) => {
    const order = enabled();
    if (!order.length) return;
    optionRefs.current[last ? order[order.length - 1] : order[0]]?.focus();
  };
  const warning = feedback?.kind === "no-signal" ? "아직 공유한 소리가 들어오지 않습니다."
    : feedback?.kind === "silent" ? systemSilentText(feedback.minutes)
    : feedback?.kind === "fault" ? (macSystemAudio() ? feedback.message : feedback.reason === "no-audio"
      ? "공유한 곳에서 소리를 받지 못했습니다."
      : "브라우저에서 소리 공유가 끝났습니다.") : null;
  return (
    <RecorderPopover open={open} opener={opener} onOpenChange={onOpenChange} label="녹음 입력 고르기">
      <div
        role="radiogroup"
        aria-label="녹음 입력"
        className="max-h-[min(56dvh,360px)] overflow-auto"
        onKeyDown={(e) => {
          const el = e.target;
          if (!(el instanceof HTMLButtonElement)) return;
          const at = optionRefs.current.indexOf(el);
          if (e.key === "ArrowDown" || e.key === "ArrowRight") { e.preventDefault(); move(at, 1); }
          else if (e.key === "ArrowUp" || e.key === "ArrowLeft") { e.preventDefault(); move(at, -1); }
          else if (e.key === "Home") { e.preventDefault(); edge(false); }
          else if (e.key === "End") { e.preventDefault(); edge(true); }
        }}
      >
        {rows.map((r, i) => {
          const system = r.input.kind === "system";
          const rowKey = inputKey(r.input);
          const on = rowKey === currentKey;
          const disabled = system ? recording === "mic" || !canShareSound : recording === "system";
          const reason = system
            ? (!canShareSound ? systemAudioUnsupported() : recording === "mic" ? "마이크 녹음 중에는 바꿀 수 없습니다." : undefined)
            : recording === "system" ? "시스템 소리 녹음 중에는 바꿀 수 없습니다." : undefined;
          return (
            <button
              key={rowKey}
              ref={(el) => { optionRefs.current[i] = el; }}
              type="button"
              role="radio"
              aria-checked={on}
              disabled={disabled}
              onClick={() => apply(r.input)}
              className={`flex min-h-11 w-full cursor-pointer items-center gap-2.5 rounded-xl px-2 py-2 text-left text-(length:--rm-size-body) outline-none focus-visible:ring-2 focus-visible:ring-brand disabled:cursor-default disabled:opacity-60 ${on ? "bg-brand-soft font-medium" : "hover:bg-hover"}`}
            >
              <span aria-hidden className={`grid size-4 shrink-0 place-items-center rounded-full border ${on ? "border-brand" : "border-line-strong"}`}>
                {on ? <span className="size-2 rounded-full bg-brand" /> : null}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate">{r.label}</span>
                {reason ? <span className="block text-(length:--rm-size-label) font-normal text-fg-muted">{reason}</span> : null}
              </span>
              {on && recording ? <LevelMeter bars={10} /> : null}
            </button>
          );
        })}
      </div>
      {warning ? (
        <div className="mt-2 space-y-2 px-2 text-(length:--rm-size-control) leading-relaxed">
          <p role="status" className="font-medium text-danger">{warning}</p>
          {recording === "system" ? <p>회의 소리가 재생 중인지 확인하세요.</p> : null}
          {onShareAgain && shortGate ? <p className="text-fg-muted">짧은 녹음을 먼저 처리한 뒤 소리를 다시 공유하세요.</p> : null}
          {onShareAgain && !shortGate ? (
            <Button
              variant="secondary"
              disabled={retryDisabled || !canShareSound}
              onClick={() => { close(true); onShareAgain(); }}
            >
              소리 다시 공유
            </Button>
          ) : null}
        </div>
      ) : null}
    </RecorderPopover>
  );
}
