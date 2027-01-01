import { useEffect, useRef } from "react";
import { Circle, Pause, Play } from "lucide-react";
import { useReducedMotion } from "motion/react";
import { cn } from "../../lib/cn.ts";
import { fmtTimer } from "../../lib/format.ts";
import { useStore } from "../../lib/store.ts";
import { flowStore } from "./flow-store.ts";
import { getAnalyser } from "./flow.ts";

const BARS = 20;
const METER_RISE_90_MS = 300;
const METER_FALL_90_MS = 900;

export type RecorderVisualPhase = "idle" | "recording" | "paused";

function sampleRecorderLevel(analyser: AnalyserNode, samples: Uint8Array<ArrayBuffer>): number {
  analyser.getByteTimeDomainData(samples);
  const start = samples.length - Math.min(samples.length, 256);
  let sum = 0;
  for (let i = start; i < samples.length; i++) {
    const value = (samples[i] - 128) / 128;
    sum += value * value;
  }
  return Math.min(1, Math.sqrt(sum / (samples.length - start)) * 3.4);
}

export function LevelMeter({ bars = BARS, idle = false, peak = 20, className }: { bars?: number; idle?: boolean; peak?: number; className?: string }) {
  const barsRef = useRef<(HTMLSpanElement | null)[]>([]);
  const system = useStore(flowStore, (s) => {
    if (s.recordingInputKind !== "system") return null;
    return !s.paused && s.systemAudioFeedback?.kind === "signal" ? "normal" : "quiet";
  });
  const flat = idle || system === "quiet";

  useEffect(() => {
    if (flat && system) {
      for (const el of barsRef.current) if (el) el.style.height = "4px";
      return;
    }
    const span = Math.max(5, peak);
    let raf = 0;
    const buf = new Uint8Array(128);
    const loop = () => {
      const an = flat ? null : getAnalyser();
      if (an) {
        an.getByteTimeDomainData(buf);
        const per = Math.max(1, Math.floor(buf.length / bars));
        for (let i = 0; i < bars; i++) {
          let sum = 0;
          for (let j = i * per; j < Math.min(buf.length, (i + 1) * per); j++) {
            const v = (buf[j]! - 128) / 128;
            sum += v * v;
          }
          const lv = Math.min(1, Math.sqrt(sum / per) * 3);
          const el = barsRef.current[i];
          if (el) el.style.height = `${Math.round(4 + lv * (span - 4))}px`;
        }
      } else {
        for (let i = 0; i < bars; i++) {
          const el = barsRef.current[i];
          if (el) el.style.height = "4px";
        }
      }
      raf = requestAnimationFrame(loop);
    };
    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, [bars, flat, system, peak]);

  return (
    <span aria-hidden className={`flex h-5 items-center gap-[3px] ${className ?? ""}`}>
      {Array.from({ length: bars }, (_, i) => (
        <span
          key={i}
          ref={(el) => { barsRef.current[i] = el; }}
          className={cn("w-0.5 rounded-full", flat ? "bg-fg-faint/50" : "bg-rec/70", system && "motion-safe:transition-colors motion-safe:duration-200")}
          style={{ height: 4 }}
        />
      ))}
    </span>
  );
}

export function EnvelopeRecordButton({
  phase,
  elapsedSec,
  onAction,
  onPointerDown,
  startLabel = "녹음 시작",
  disabled = false,
  recordStartAttr = false,
}: {
  phase: RecorderVisualPhase;
  elapsedSec: number;
  onAction: () => void;
  onPointerDown?: (e: React.PointerEvent<HTMLButtonElement>) => void;
  startLabel?: string;
  disabled?: boolean;
  recordStartAttr?: boolean;
}) {
  const reduced = useReducedMotion();
  const system = useStore(flowStore, (s) => {
    if (s.recordingInputKind !== "system") return null;
    return !s.paused && s.systemAudioFeedback?.kind === "signal" ? "normal" : "quiet";
  });
  const active = phase === "recording" && system !== "quiet";
  const fillRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    const fill = fillRef.current;
    if (!active || reduced || !fill) return;
    let samples = new Uint8Array(0);
    let level = 0;
    let rendered = 0;
    let last = performance.now();
    let raf = 0;

    const tick = (now: number) => {
      const elapsed = Math.min(100, Math.max(0, now - last));
      last = now;
      const analyser = getAnalyser();
      if (analyser && analyser.fftSize !== samples.length) samples = new Uint8Array(analyser.fftSize);
      const target = analyser ? sampleRecorderLevel(analyser, samples) : 0;
      const settleMs = target > level ? METER_RISE_90_MS : METER_FALL_90_MS;
      level += (target - level) * (1 - 0.1 ** (elapsed / settleMs));
      const visible = Math.round(level * 1000) / 1000;
      if (visible !== rendered) {
        fill.style.transform = `scaleY(${visible})`;
        rendered = visible;
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(raf);
      fill.style.transform = "scaleY(0)";
    };
  }, [active, reduced]);

  const actionLabel =
    phase === "idle" ? startLabel : phase === "paused" ? "다시 녹음" : "일시정지";
  const Glyph = phase === "recording" ? Pause : phase === "paused" ? Play : Circle;

  return (
    <button
      type="button"
      aria-label={actionLabel}
      title={actionLabel}
      data-record-start={recordStartAttr || undefined}
      disabled={disabled}
      onPointerDown={onPointerDown}
      onClick={onAction}
      className="group relative inline-flex min-h-11 cursor-pointer flex-col items-center justify-center gap-1.5 rounded-2xl py-1 select-none focus-visible:ring-2 focus-visible:ring-brand disabled:pointer-events-none disabled:opacity-45"
    >
      <span
        aria-hidden
        className={cn(
          "relative isolate grid size-[52px] place-items-center overflow-hidden rounded-[17px] border bg-surface motion-safe:transition-transform motion-safe:duration-150 motion-safe:group-active:scale-95",
          active ? "border-rec/45 group-active:border-rec" : "border-line-strong group-active:border-fg-muted",
        )}
      >
        {active ? (
          <span
            ref={fillRef}
            data-record-meter
            className="pointer-events-none absolute inset-0 origin-bottom border-t border-rec/50 bg-rec-soft motion-reduce:hidden"
            style={{ transform: "scaleY(0)" }}
          />
        ) : null}
        <Glyph className={cn(
          "relative size-4 fill-current text-fg",
          phase === "idle" && "size-3 text-rec",
          phase === "paused" && "translate-x-px",
        )} />
      </span>
      <div className="flex items-center justify-center gap-1.5 leading-none">
        <span
          aria-hidden
          className={cn(
            "size-1.5 rounded-full transition-all duration-200",
            phase === "recording"
              ? "bg-rec shadow-[0_0_5px_var(--c-rec)]"
              : phase === "paused"
                ? "bg-fg-faint"
                : "bg-rec/75 group-hover:bg-rec",
          )}
        />
        <span
          aria-label="녹음 시간"
          className={cn(
            "font-mono text-(length:--rm-size-meter) font-medium tabular-nums transition-colors duration-200",
            phase === "idle" ? "text-fg-muted" : "text-fg",
          )}
        >
          {fmtTimer(phase === "idle" ? 0 : elapsedSec)}
        </span>
      </div>
    </button>
  );
}
