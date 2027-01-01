import { useId, useRef, useState } from "react";
import { ArrowUp, FileAudio, X } from "lucide-react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { fmtBytes } from "../../lib/format.ts";
import { cn } from "../../lib/cn.ts";
import type { FlowState } from "./flow-store.ts";

export function AudioDrop({ file, progress, accepted, disabled, onChoose, onDrop, onClose }: {
  file: FlowState["selectedFile"];
  progress: { ratio: number | null } | null;
  accepted: boolean;
  disabled: boolean;
  onChoose: () => void;
  onDrop: (file: File) => boolean;
  onClose: () => void;
}) {
  const [dragging, setDragging] = useState(false);
  const [chip, setChip] = useState<{ name: string; x: number; y: number } | null>(null);
  const core = useRef<HTMLDivElement>(null);
  const hintId = useId();
  const reduced = useReducedMotion();
  const ratio = progress?.ratio;
  const percent = ratio == null ? null : Math.round(Math.min(1, Math.max(0, ratio)) * 100);
  const title = accepted ? "녹음 파일을 받았습니다" : progress ? "녹음 파일을 올리는 중" : file ? "다른 녹음 파일을 선택하려면 누르세요" : "녹음 파일을 여기에 놓으세요";
  const hint = file ? `${file.name} · ${fmtBytes(file.size)}` : "또는 눌러서 녹음 파일 선택";
  const near = dragging && !disabled;
  const spring = (stiffness: number, damping: number) => reduced ? { duration: 0 } : { type: "spring" as const, stiffness, damping };
  const motionIcon = { initial: reduced ? false : { opacity: 0, scale: 0.7, y: 6 }, animate: { opacity: 1, scale: 1, y: 0 }, exit: { opacity: 0, scale: 0.7, y: -6 } };
  return (
    <div className="relative mx-auto mb-2 w-full max-w-[296px]">
      <motion.div
        className={cn("relative flex flex-col items-center justify-center gap-3 overflow-hidden rounded-[28px] px-4 pt-2 pb-3 text-center motion-safe:transition-colors", near ? "bg-press" : "bg-hover", file || progress || accepted ? "min-h-[138px]" : "min-h-[clamp(146px,27dvh,216px)]")}
        animate={{ scale: reduced || !near ? 1 : 1.025 }}
        whileTap={reduced || disabled ? undefined : { scale: 0.975 }}
        transition={spring(380, 16)}
        onDragOver={(event) => {
          if (!event.dataTransfer.types.includes("Files")) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = disabled ? "none" : "copy";
          setDragging(!disabled);
        }}
        onDragLeave={(event) => {
          if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return;
          setDragging(false);
        }}
        onDrop={(event) => {
          if (!event.dataTransfer.types.includes("Files")) return;
          event.preventDefault();
          setDragging(false);
          const chosen = event.dataTransfer.files[0];
          if (disabled || !chosen || !onDrop(chosen) || reduced) return;
          const rect = core.current?.getBoundingClientRect();
          if (!rect) return;
          setChip({ name: chosen.name, x: event.clientX - rect.left - rect.width / 2, y: event.clientY - rect.top - rect.height / 2 });
        }}
      >
        <motion.div
          ref={core}
          aria-hidden
          className={cn("relative grid size-[72px] shrink-0 place-items-center rounded-full bg-press", (file || progress || accepted) && "size-[56px]")}
          initial={false}
          animate={{ y: reduced || !near ? 0 : -5, scale: chip ? [1, 1.2, 1] : 1 }}
          transition={{ ...spring(420, 14), scale: { duration: reduced ? 0 : 0.36, times: [0, 0.4, 1] } }}
        >
          <AnimatePresence initial={false}>
            {accepted ? (
              <motion.span
                key="accepted" className="absolute inset-0 grid place-items-center rounded-full bg-brand text-canvas"
                initial={reduced ? false : { scale: 0 }} animate={{ scale: 1 }} exit={{ scale: 0 }}
                transition={spring(260, 21)}
              >
                <svg className="size-[30px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                  <motion.path d="M5 12.5l4.5 4.5L19 7.5" initial={reduced ? false : { pathLength: 0 }} animate={{ pathLength: 1 }} transition={{ duration: reduced ? 0 : 0.35 }} />
                </svg>
              </motion.span>
            ) : progress ? (
              <motion.span key="progress" className="absolute inset-0 grid place-items-center text-(length:--rm-size-section) font-semibold tabular-nums" {...motionIcon} transition={spring(420, 30)}>
                <svg viewBox="0 0 72 72" className={cn("absolute inset-0 size-full -rotate-90", percent == null && "motion-safe:animate-spin")} fill="none" strokeWidth="3" strokeLinecap="round">
                  <circle cx="36" cy="36" r="33" className="stroke-line-strong" />
                  <motion.circle cx="36" cy="36" r="33" className="stroke-fg"
                    initial={false} animate={{ pathLength: percent == null ? 0.24 : percent / 100 }}
                    transition={{ duration: reduced ? 0 : 0.2 }} />
                </svg>
                {percent == null ? null : `${percent}%`}
              </motion.span>
            ) : (
              <motion.span key="arrow" className="absolute inset-0 grid place-items-center" {...motionIcon} transition={spring(420, 30)}>
                <ArrowUp className="size-[26px]" />
              </motion.span>
            )}
          </AnimatePresence>
          {chip ? (
            <motion.span
              className="pointer-events-none absolute top-1/2 left-1/2 z-10 inline-flex h-11 max-w-[208px] -translate-1/2 items-center gap-2 rounded-[14px] bg-inverse px-3 text-(length:--rm-size-control) font-semibold whitespace-nowrap text-inverse-fg"
              initial={{ x: chip.x, y: chip.y, scale: 1, opacity: 1 }}
              animate={{ x: 0, y: 0, scale: 0.1, opacity: 0 }}
              transition={spring(520, 34)}
              onAnimationComplete={() => setChip(null)}
            >
              <FileAudio className="size-4 shrink-0" /><span className="truncate">{chip.name}</span>
            </motion.span>
          ) : null}
        </motion.div>
        <div className="min-w-0 w-full">
          <AnimatePresence initial={false} mode="popLayout">
            <motion.div key={title} {...motionIcon} transition={spring(360, 30)} className="text-(length:--rm-size-reading) font-semibold">
              {title}
            </motion.div>
          </AnimatePresence>
          <div id={hintId} title={file?.name} className="truncate text-(length:--rm-size-label) text-fg-muted">{hint}</div>
        </div>
        <button
          type="button"
          autoFocus={!disabled}
          className="absolute inset-0 cursor-pointer rounded-[28px] focus-visible:outline-offset-[-3px] disabled:cursor-default"
          aria-label="녹음 파일 고르기"
          aria-describedby={hintId}
          disabled={disabled}
          onClick={onChoose}
        />
      </motion.div>
      <button
        type="button"
        aria-label="녹음 파일 영역 닫기"
        onClick={onClose}
        className="absolute top-1.5 right-1.5 grid size-11 cursor-pointer place-items-center rounded-full text-fg-muted hover:bg-press hover:text-fg"
      >
        <X className="size-4" />
      </button>
    </div>
  );
}
