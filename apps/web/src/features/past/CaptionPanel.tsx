import { Component, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { CaptionTranslationPicker } from "../../ui/CaptionTranslationPicker.tsx";
import { Dot, PaneState, type Tone } from "../../ui/status.tsx";
import { cn } from "../../lib/cn.ts";
import { setCaptionTranslation as updateCaptionTranslation, captionTranslationTargetError, watchViewerCaptions, type CaptionView, type ViewerCaption } from "../../lib/caption-results.ts";
import { captionStreamPref, setCaptionStreamEnabled, setLastTranslationLang } from "../../lib/caption-stream-pref.ts";
import { captionResults } from "../new/flow.ts";
import type { NoteView } from "../note/device.ts";

function selectCaption() {
  return captionResults.get();
}

type Placeholder = "ready" | "connecting" | null;
type PanelView = CaptionView | (ViewerCaption & { sid: string; resynced: false });
type StreamControl = Readonly<{
  enabled: boolean;
  onToggle: () => void;
  lastTranslationLang: string;
  onRememberTranslationLang: (code: string) => void;
}>;

function CaptionSwitch({
  checked,
  onToggle,
  label,
  ariaLabel,
  disabled = false,
}: {
  checked: boolean;
  onToggle: () => void;
  label: string;
  ariaLabel: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={onToggle}
      className="inline-flex min-h-11 shrink-0 cursor-pointer items-center gap-2 rounded-sm px-2.5 text-(length:--rm-size-control) font-medium text-fg-muted transition-colors duration-150 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transition-none"
    >
      <span
        aria-hidden
        className={cn(
          "relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors duration-150 motion-reduce:transition-none",
          checked ? "border-brand bg-brand" : "border-line-strong bg-line-strong",
        )}
      >
        <span
          className={cn(
            "inline-block size-3.5 rounded-full bg-canvas shadow-xs transition-transform duration-150 motion-reduce:transition-none",
            checked ? "translate-x-4" : "translate-x-0.5",
          )}
        />
      </span>
      <span className={checked ? "text-fg" : "text-fg-muted"}>{label}</span>
    </button>
  );
}

function CaptionHeader({
  tone,
  pulse,
  title,
  resynced = false,
  streamControl,
}: {
  tone: Tone;
  pulse?: boolean;
  title: string;
  resynced?: boolean;
  streamControl?: StreamControl;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Dot tone={tone} pulse={pulse} className="size-2" />
      <h2 className="text-(length:--rm-size-control) font-semibold text-fg">{title}</h2>
      {resynced || streamControl ? (
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {resynced ? (
            <span className="text-(length:--rm-size-small) text-fg-faint">최근 문장만 다시 동기화됐습니다</span>
          ) : null}
          {streamControl ? (
            <CaptionSwitch
              checked={streamControl.enabled}
              onToggle={streamControl.onToggle}
              label={streamControl.enabled ? "켜짐" : "꺼짐"}
              ariaLabel="실시간 자막 스트림"
            />
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function CaptionBody({ sid, placeholder, view, canConfigureTranslation, streamControl }: { sid: string; placeholder: Placeholder; view: PanelView; canConfigureTranslation?: boolean; streamControl?: StreamControl }) {
  const live = view.kind === "live" ? view : null;
  const recorderLive = live && "run" in live ? live : null;
  const translation = live?.translation;
  const translationOn = !!translation && translation.status !== "off";
  const [displayMode, setDisplayMode] = useState<"translated" | "source">("translated");
  const [pendingTarget, setPendingTarget] = useState(false);
  const [targetError, setTargetError] = useState<string | null>(null);
  const linesRef = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  useLayoutEffect(() => {
    following.current = true;
  }, [sid]);
  useLayoutEffect(() => {
    const lines = linesRef.current;
    if (lines && following.current) lines.scrollTop = lines.scrollHeight;
  });
  const changeTarget = async (next: string | null) => {
    if (!recorderLive || pendingTarget) return;
    setPendingTarget(true);
    setTargetError(null);
    const result = await updateCaptionTranslation(sid, recorderLive.run, next);
    const current = captionResults.get();
    if (!("run" in current) || current.sid !== sid || current.run !== recorderLive.run) return;
    setPendingTarget(false);
    if (result.ok) {
      if (next) setDisplayMode("translated");
    } else {
      setTargetError(captionTranslationTargetError(result));
    }
  };
  if (streamControl && !streamControl.enabled) {
    if (placeholder === null && (view.kind === "hidden" || view.sid !== sid)) return null;
    return (
      <section
        aria-label="실시간 자막"
        data-caption-panel="off"
        className="border-b border-line bg-surface px-5 py-3 sm:px-8"
      >
        <CaptionHeader tone="neutral" title="실시간 자막" streamControl={streamControl} />
        <div className="mt-2 flex min-h-11 flex-col justify-center gap-1">
          <p role="status" aria-live="polite" className="text-(length:--rm-size-body) leading-6 text-fg-faint">
            {placeholder === "ready"
              ? "실시간 자막이 꺼져 있습니다. 녹음을 시작해도 자막은 연결되지 않으며, 필요할 때 켤 수 있습니다."
              : "실시간 자막이 꺼져 있습니다. 녹음은 계속되고 있습니다."}
          </p>
        </div>
      </section>
    );
  }
  if (view.kind === "hidden") {
    if (!placeholder) return null;
    return (
      <section
        aria-label="실시간 자막"
        data-caption-panel={placeholder}
        className="border-b border-line bg-surface px-5 py-3 sm:px-8"
      >
        <CaptionHeader
          tone={placeholder === "connecting" ? "progress" : "neutral"}
          pulse={placeholder === "connecting"}
          title="실시간 자막"
          streamControl={streamControl}
        />
        <div className="mt-2 flex min-h-11 flex-col justify-center gap-1">
          <p role="status" aria-live="polite" className="text-(length:--rm-size-body) leading-6 text-fg-faint">
            {placeholder === "ready" ? "녹음을 시작하면 여기에 자막이 표시됩니다." : "자막을 연결하고 있습니다."}
          </p>
        </div>
      </section>
    );
  }
  if (view.sid !== sid) return null;
  if (view.kind === "failed") {
    const message = view.reason === "budget" ? "자막 사용 한도를 다 썼습니다."
      : view.reason === "unsupported-language" ? "선택한 발화 언어 조합은 실시간 자막에서 지원하지 않습니다."
        : "자막 연결에 실패했습니다.";
    return (
      <section
        aria-label="실시간 자막"
        data-caption-panel="failed"
        className="border-b border-line bg-surface px-5 py-3 sm:px-8"
      >
        <CaptionHeader tone="danger" title="자막 오류" streamControl={streamControl} />
        <div className="mt-2 flex min-h-11 flex-col justify-center gap-1 opacity-70">
          <p role="status" aria-live="polite" className="text-(length:--rm-size-body) leading-6 text-fg-faint">
            자막이 나오면 여기에 표시됩니다.
          </p>
        </div>
        <PaneState kind="error" className="mt-2 px-0 py-0">{message} 녹음은 계속되고 있습니다.</PaneState>
      </section>
    );
  }
  if (view.kind === "tap") {
    return (
      <section
        aria-label="실시간 자막"
        data-caption-panel="tap"
        className="border-b border-line bg-surface px-5 py-3 sm:px-8"
      >
        <CaptionHeader tone="neutral" title="실시간 자막" streamControl={streamControl} />
        <div className="mt-2 flex min-h-11 flex-col justify-center gap-1">
          <p role="status" aria-live="polite" className="text-(length:--rm-size-body) leading-6 text-fg">
            화면을 한 번 누르면 자막이 시작됩니다.
          </p>
        </div>
      </section>
    );
  }
  const paused = view.kind === "paused";
  const finals = "finals" in view ? view.finals : [];
  const partial = live?.partial;
  const showTranslated = translationOn && displayMode === "translated";
  const status = view.kind === "retrying"
    ? "자막에 다시 연결하고 있습니다."
    : partial?.text ?? (finals.length === 0 ? "자막이 나오면 여기에 표시됩니다." : "");
  return (
    <section
      aria-label="실시간 자막"
      data-caption-panel={view.kind}
      className="border-b border-line bg-surface px-5 py-3 sm:px-8"
    >
      <CaptionHeader
        tone={paused ? "neutral" : "progress"}
        pulse={!!live}
        title={paused ? "자막 일시정지 중" : "실시간 자막"}
        resynced={Boolean(live && live.resynced)}
        streamControl={streamControl}
      />
      {live && (canConfigureTranslation || translationOn) ? (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {canConfigureTranslation ? (
            streamControl ? (
              <div className="inline-flex items-center rounded-md border border-line bg-raised">
                <CaptionSwitch
                  checked={translationOn}
                  disabled={pendingTarget || !live}
                  onToggle={() => {
                    void changeTarget(translationOn ? null : streamControl.lastTranslationLang);
                  }}
                  label="실시간 번역"
                  ariaLabel="실시간 자막 번역"
                />
                <span aria-hidden className="h-5 w-px bg-line" />
                <CaptionTranslationPicker
                  value={translation && translation.status !== "off" ? (translation.targetLanguage ?? null) : null}
                  fallbackValue={streamControl.lastTranslationLang}
                  embedded
                  disabled={pendingTarget || !live}
                  onChange={(next) => {
                    if (next !== null) streamControl.onRememberTranslationLang(next);
                    void changeTarget(next);
                  }}
                />
              </div>
            ) : (
              <CaptionTranslationPicker
                value={translation && translation.status !== "off" ? (translation.targetLanguage ?? null) : null}
                disabled={pendingTarget || !live}
                onChange={(next) => {
                  void changeTarget(next);
                }}
              />
            )
          ) : null}
          {translationOn ? (
            <div
              role="group"
              aria-label="자막 표시 언어"
              className={cn(
                "inline-flex items-center gap-0.5 rounded-md border border-line bg-raised p-0.5",
                canConfigureTranslation && "ml-auto",
              )}
            >
              <button
                type="button"
                aria-pressed={displayMode === "translated"}
                onClick={() => setDisplayMode("translated")}
                className={cn(
                  "min-h-11 cursor-pointer rounded-sm px-3 text-(length:--rm-size-control) transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand motion-reduce:transition-none",
                  displayMode === "translated" ? "bg-surface font-medium text-fg shadow-xs" : "text-fg-muted hover:text-fg",
                )}
              >
                번역
              </button>
              <button
                type="button"
                aria-pressed={displayMode === "source"}
                onClick={() => setDisplayMode("source")}
                className={cn(
                  "min-h-11 cursor-pointer rounded-sm px-3 text-(length:--rm-size-control) transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand motion-reduce:transition-none",
                  displayMode === "source" ? "bg-surface font-medium text-fg shadow-xs" : "text-fg-muted hover:text-fg",
                )}
              >
                원문
              </button>
            </div>
          ) : null}
        </div>
      ) : null}
      {targetError ? <PaneState kind="error" className="mt-2 px-0 py-0">{targetError}</PaneState> : null}
      <div
        ref={linesRef}
        onScroll={({ currentTarget }) => {
          following.current = currentTarget.scrollHeight - currentTarget.scrollTop - currentTarget.clientHeight < 32;
        }}
        className={cn("mt-2 flex max-h-56 flex-col gap-1 overflow-y-auto overscroll-contain", !paused && "min-h-11")}
      >
        {finals.map((line) => {
          const entry = line.translation;
          const text = showTranslated && entry?.status === "translated" && entry.text ? entry.text : line.text;
          return (
            <p key={`${line.id}-${line.revision}`} className="text-(length:--rm-size-body) leading-6 text-fg">
              {text}
            </p>
          );
        })}
        {paused ? null : (
          <p
            role="status"
            className={cn("text-(length:--rm-size-body) leading-6 empty:absolute", partial ? "text-fg" : "text-fg-faint")}
          >
            {status}
          </p>
        )}
      </div>
      {paused ? (
        <PaneState kind="empty" className="mt-2 px-0 py-0">자막을 잠시 멈췄습니다.</PaneState>
      ) : null}
      {live && live.inputGaps > 0 ? (
        <PaneState kind="empty" className="mt-2 px-0 py-0">일부 음성 구간의 자막이 누락됐습니다. 녹음은 계속되고 있습니다.</PaneState>
      ) : null}
      {translation?.status === "degraded" ? (
        <PaneState kind="empty" className="mt-2 px-0 py-0">일부 구간의 번역이 지연되고 있습니다. 원문 자막과 녹음은 계속됩니다.</PaneState>
      ) : null}
      {translation?.status === "halted" ? (
        <PaneState kind="empty" className="mt-2 px-0 py-0">번역 한도 또는 연결 문제로 번역을 중단했습니다. 원문 자막과 녹음은 계속됩니다.</PaneState>
      ) : null}
    </section>
  );
}

function LocalCaptionBody({ sid, placeholder }: { sid: string; placeholder: Placeholder }) {
  const view = useSyncExternalStore(captionResults.subscribe, selectCaption, selectCaption);
  const pref = useSyncExternalStore(captionStreamPref.subscribe, captionStreamPref.get, captionStreamPref.get);
  return (
    <CaptionBody
      key={("run" in view && view.run) || sid}
      sid={sid}
      placeholder={placeholder}
      view={view}
      canConfigureTranslation={view.kind === "live"}
      streamControl={{
        enabled: pref.streamEnabled,
        onToggle: () => setCaptionStreamEnabled(!pref.streamEnabled),
        lastTranslationLang: pref.lastTranslationLang,
        onRememberTranslationLang: setLastTranslationLang,
      }}
    />
  );
}

function subscribeVisibility(listener: () => void): () => void {
  document.addEventListener("visibilitychange", listener);
  return () => document.removeEventListener("visibilitychange", listener);
}

function ViewerCaptionBody({ sid }: { sid: string }) {
  const visible = useSyncExternalStore(subscribeVisibility, () => !document.hidden, () => false);
  return visible ? <ViewerCaptionPoll sid={sid} /> : null;
}

function ViewerCaptionPoll({ sid }: { sid: string }) {
  const [captions, setCaptions] = useState<ViewerCaption | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    void watchViewerCaptions(sid, controller.signal, setCaptions);
    return () => controller.abort();
  }, [sid]);
  if (!captions) return null;
  return <CaptionBody sid={sid} placeholder={null} view={{ ...captions, sid, resynced: false }} canConfigureTranslation={false} />;
}

export class CaptionBoundary extends Component<{ children: ReactNode }> {
  state: { failed: boolean } = { failed: false };
  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }
  componentDidCatch(): void {
    try {
      if (!this.state.failed) this.setState({ failed: true });
    } catch {}
  }
  render(): ReactNode {
    if (this.state.failed) {
      return (
        <section
          aria-label="실시간 자막"
          data-caption-panel="failed"
          className="border-b border-line bg-surface px-5 py-3 sm:px-8"
        >
          <div className="flex items-center gap-2">
            <Dot tone="danger" className="size-2" />
            <h2 className="text-(length:--rm-size-control) font-semibold text-fg">자막 오류</h2>
          </div>
          <PaneState kind="error" className="mt-2 px-0 py-0">자막 연결에 실패했습니다. 녹음은 계속되고 있습니다.</PaneState>
        </section>
      );
    }
    return this.props.children;
  }
}

export function CaptionPanel({ view, placeholder = null, watching }: { view: NoteView; placeholder?: Placeholder; watching: boolean }) {
  if (view.kind !== "meeting") return null;
  const sid = view.sid;
  return (
    <CaptionBoundary key={sid}>
      {watching ? <ViewerCaptionBody sid={sid} /> : <LocalCaptionBody sid={sid} placeholder={placeholder} />}
    </CaptionBoundary>
  );
}
