import { lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import { List, ListItem } from "@astryxdesign/core/List";
import { Popover } from "@astryxdesign/core/Popover";
import { Selector } from "@astryxdesign/core/Selector";
import { Spinner } from "@astryxdesign/core/Spinner";
import { findVersion } from "../../lib/format.ts";
import { Segmented } from "../../ui/segmented.tsx";
import { Check, Copy, Download } from "lucide-react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { cn } from "../../lib/cn.ts";
import { ApiError, errMsg, getJSON, postJSON, q } from "../../lib/api.ts";
import { has } from "../../lib/config.ts";
import { liveStore } from "../../lib/live.ts";
import { useStore } from "../../lib/store.ts";
import { buttonClass, Button } from "../../ui/button.tsx";
import { HWPX_TEMPLATES, wsOp, wsStore, copyButtonLabel } from "./workspace-store.ts";
import {
  BriefRequestTracker,
  canShareBrief,
  parseShareBriefPayload,
  settleShareBriefState,
  shareBriefContextKey,
  shareBriefSourceLabel,
  type ShareBriefState,
} from "./share-brief.ts";

import { confirmedDate } from "./form-rules.ts";

const FormExport = lazy(() => import("./FormExport.tsx"));

export function ExportPopover({ meetingDate, transcriptOnly = false }: { meetingDate?: string; transcriptOnly?: boolean }) {
  const headingId = useId();
  const s = useStore(wsStore());
  const op = wsOp();
  const current = HWPX_TEMPLATES.find((t) => t.value === s.hwpxTemplate) ?? HWPX_TEMPLATES[0];
  const [open, setOpen] = useState(false);
  const [openedByPointer, setOpenedByPointer] = useState(false);
  const item = buttonClass({ variant: "ghost", size: "md", className: "w-full justify-start max-sm:h-11 pointer-coarse:min-h-11" });
  const hasExternal = (findVersion(s.versionIndex, s.currentVersion)?.files ?? []).some((f) => f?.kind === "external");
  useEffect(() => { if (!hasExternal && s.hwpxVariant === "external") op.onHwpxVariantChange("main"); }, [hasExternal, s.hwpxVariant]);
  return (
    <Popover
      presentation="adaptive"
      placement="below"
      alignment="end"
      label="내보내기"
      width={288}
      isOpen={open}
      onOpenChange={(next) => {
        if (next && !(transcriptOnly && s.transcript.status === "ready")) void op.loadTranscript();
        setOpen(next);
      }}
      className="astryx-workspace"
      content={(
        <div className="astryx-workspace max-h-[calc(100dvh-96px)] overflow-y-auto">
          <h2
            id={headingId}
            data-autofocus={openedByPointer ? "" : undefined}
            tabIndex={openedByPointer ? -1 : undefined}
            className="px-2 pb-1 text-(length:--rm-size-small) font-medium text-fg-faint outline-none"
          >파일로 받기</h2>
          <List aria-label="내려받을 파일 목록" density="compact" hasDividers>
            {transcriptOnly ? null : <FileRow href={s.mdHref} label="회의록 (Markdown)" />}
            {s.transcript.status === "ready" ? <>
              <FileRow href={s.transcriptTxtHref} label="녹취 (TXT)" />
              <FileRow href={s.transcriptSrtHref} label="자막 (SRT)" />
            </> : (
              <ListItem
                isDisabled
                label="녹취 (TXT) · 자막 (SRT)"
                description={
                  <span role="status">
                    {s.transcript.status === "error" ? `녹취를 불러오지 못했습니다: ${s.transcript.error}`
                      : s.transcript.status === "empty" ? "전체 녹취가 없어 내려받을 수 없습니다."
                      : "녹취를 불러오는 중입니다."}
                  </span>
                }
              />
            )}
          </List>
          {s.transcript.status === "error" ? <Button variant="ghost" size="md" className={item} onClick={() => void op.loadTranscript()}>녹취 다시 확인</Button> : null}
          {transcriptOnly ? null : <>
            <hr className="my-2 border-line" />
            {has("hwpx") || (s.sid && s.currentVersion) ? <p className="px-2 pb-1 text-(length:--rm-size-small) font-medium text-fg-faint">HWPX</p> : null}
            {hasExternal ? (
              <Segmented
                label="HWPX 결과 종류"
                value={s.hwpxVariant}
                onChange={(v) => op.onHwpxVariantChange(v === "external" ? "external" : "main")}
                className="mb-2 w-full [&>button]:flex-1 [&>button]:justify-center"
                options={[
                  { value: "main", label: "기록용" },
                  { value: "external", label: "제출용" },
                ]}
              />
            ) : null}
            {!has("hide-hwpx-form") && s.sid && s.currentVersion ? <details className="mb-2">
              <summary className="cursor-pointer p-2">내 한글 양식</summary>
              <Suspense fallback={<span>양식 도구를 불러오고 있습니다.</span>}>
                <FormExport key={JSON.stringify([s.sid,s.currentVersion,s.hwpxVariant])} sid={s.sid} version={s.currentVersion} confirmed={confirmedDate(s.confirmed, s.currentVersion, meetingDate)} variant={s.hwpxVariant}/>
              </Suspense>
            </details> : null}
            {has("hwpx") ? <>
              <Selector
                label="HWPX 서식"
                isLabelHidden
                description={current.title}
                variant="input"
                value={s.hwpxTemplate}
                onChange={(v) => op.onHwpxTemplateChange(v)}
                options={HWPX_TEMPLATES.map((t) => ({ value: t.value, label: t.label, description: t.title }))}
              />
              <HwpxRenderAction
                busy={s.hwpxBusy}
                href={s.hwpxHref}
                enabled={s.currentVersion != null}
                onRender={() => void op.onHwpxRender()}
              />
              {s.hwpxStatus && (s.hwpxStatusError || (!s.hwpxBusy && !s.hwpxHref)) ? (
                <p role="status" className="mt-2 text-(length:--rm-size-label) leading-snug text-fg-muted">{s.hwpxStatus}</p>
              ) : null}
              {s.hwpxStatusError ? <Button variant="ghost" size="md" className="max-sm:h-11 pointer-coarse:min-h-11" onClick={() => void op.refreshHwpxStatus()}>다시 확인</Button> : null}
            </> : null}
            <ShareBrief />
            <hr className="my-2 border-line" />
            <Button variant="ghost" size="md" className={cn("w-full justify-start max-sm:h-11 pointer-coarse:min-h-11", s.copied && "copy-flash")} onClick={() => void op.onCopy()}>
              {s.copied ? <Check className="text-brand" /> : <Copy />}
              {copyButtonLabel(s)}
            </Button>
            {s.copyMsg ? <p role="status" className="px-2 text-(length:--rm-size-label) leading-snug text-fg-muted">{s.copyMsg}</p> : null}
          </>}
        </div>
      )}
    >
      <Button variant="ghost" size="icon" aria-label="내보내기" title="내보내기" onClickCapture={(event) => setOpenedByPointer(event.detail > 0)}><Download /></Button>
    </Popover>
  );
}

function FileRow({ href, label }: { href: string; label: string }) {
  const control = useRef<HTMLElement | null>(null);
  return (
    <ListItem
      interactiveRef={control}
      startContent={<Download aria-hidden className="size-4 shrink-0 text-fg-faint" />}
      label={(
        <a
          ref={(el) => { control.current = el; }}
          href={href}
          download
          className="block truncate text-(length:--rm-size-control) text-fg"
        >
          {label}
        </a>
      )}
    />
  );
}

function HwpxRenderAction({ busy, href, enabled, onRender }: {
  busy: boolean;
  href: string | null;
  enabled: boolean;
  onRender: () => void;
}) {
  const reduced = useReducedMotion();
  const ready = !!href && !busy;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <motion.div
        initial={false}
        animate={{ width: busy ? 44 : ready ? 128 : 112 }}
        transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 300, damping: 22 }}
        className={cn("relative h-9 max-w-full max-sm:h-11 pointer-coarse:min-h-11 overflow-hidden rounded-full transition-colors motion-reduce:transition-none", ready ? "bg-brand text-inverse-fg" : "bg-inverse text-inverse-fg")}
      >
        <AnimatePresence initial={false} mode="popLayout">
          {ready ? (
            <motion.a
              key="download"
              href={href}
              download
              initial={reduced ? false : { opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 220, damping: 20 }}
              className="absolute inset-0 flex items-center justify-center gap-1.5 whitespace-nowrap font-sans text-(length:--rm-size-control) font-semibold focus-visible:outline-2 focus-visible:-outline-offset-4"
            >
              <svg aria-hidden="true" viewBox="0 0 20 20" className="size-[18px]" fill="none">
                <motion.path d="m4 10 4 4 8-8" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"
                  initial={reduced ? false : { pathLength: 0 }} animate={{ pathLength: 1 }}
                  transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 120, damping: 20, delay: 0.15 }}
                />
              </svg>
              HWPX 내려받기
            </motion.a>
          ) : (
            <button key="render" type="button" disabled={busy || !enabled} aria-label={busy ? "HWPX 만드는 중" : undefined}
              onClick={onRender} className="absolute inset-0 grid place-items-center whitespace-nowrap font-sans text-(length:--rm-size-control) font-semibold focus-visible:outline-2 focus-visible:-outline-offset-4">
              <motion.span
                key={busy ? "busy" : "label"}
                initial={reduced ? false : { opacity: 0, y: busy ? 0 : 14 }}
                animate={{ opacity: 1, y: 0 }}
                transition={reduced ? { duration: 0 } : { type: "spring", stiffness: busy ? 300 : 400, damping: busy ? 28 : 30 }}
              >
                {busy ? <Spinner shade="inherit" size="sm" aria-label="HWPX 만드는 중" /> : "HWPX 만들기"}
              </motion.span>
            </button>
          )}
        </AnimatePresence>
      </motion.div>
      {ready ? <Button variant="ghost" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" onClick={onRender}>다시 만들기</Button> : null}
    </div>
  );
}

function ShareBrief() {
  const s = useStore(wsStore());
  const live = useStore(liveStore);
  const [state, setState] = useState<ShareBriefState | null>(null);
  const [draft, setDraft] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [conflict, setConflict] = useState(false);
  const sid = s.sid;
  const version = s.currentVersion;
  const contextKey = shareBriefContextKey(sid, version, live.me);
  const trackerRef = useRef<BriefRequestTracker | null>(null);
  if (trackerRef.current === null) trackerRef.current = new BriefRequestTracker();
  useEffect(() => {
    trackerRef.current?.next();
    setState(null);
    setDraft("");
    setEditing(false);
    setMsg("");
    setConflict(false);
    setBusy(false);
  }, [contextKey]);
  if (!sid || !version) return null;
  const handlers = { setState, setDraft, setEditing, setMessage: setMsg, setConflict, setBusy };
  const load = async (keepDraft = false) => {
    const tracker = trackerRef.current;
    if (!tracker) return;
    const myId = tracker.next();
    const reqSid = sid;
    const reqVersion = version;
    setBusy(true);
    setMsg("공유 요약을 확인하는 중입니다.");
    try {
      const data = await getJSON(`/api/meetings/minutes/share-brief?${q({ session_id: reqSid, version: reqVersion })}`);
      settleShareBriefState(
        tracker,
        myId,
        { ok: true, state: parseShareBriefPayload(data), keepDraft },
        handlers,
      );
    } catch (err) {
      settleShareBriefState(
        tracker,
        myId,
        { ok: false, error: `공유 요약을 불러오지 못했습니다: ${errMsg(err)}`, conflict: keepDraft },
        handlers,
      );
    }
  };
  const save = async () => {
    const tracker = trackerRef.current;
    if (!tracker) return;
    const sourceSha256 = state?.sourceSha256.trim() ?? "";
    if (!sourceSha256) {
      setMsg("기준 판본 정보를 확인할 수 없습니다. 공유 요약을 다시 불러온 뒤 저장하세요.");
      return;
    }
    const myId = tracker.next();
    const reqSid = sid;
    const reqVersion = version;
    setBusy(true);
    setMsg("공유 요약을 저장하는 중입니다.");
    try {
      const data = await postJSON("/api/meetings/minutes/share-brief", {
        session_id: reqSid,
        version: reqVersion,
        brief: draft,
        source_sha256: sourceSha256,
      });
      settleShareBriefState(
        tracker,
        myId,
        { ok: true, state: parseShareBriefPayload(data) },
        handlers,
      );
    } catch (err) {
      settleShareBriefState(
        tracker,
        myId,
        { ok: false, error: `공유 요약을 저장하지 못했습니다: ${errMsg(err)}`, conflict: err instanceof ApiError && err.status === 409 },
        handlers,
      );
    }
  };
  const shareable = canShareBrief(state);
  const copy = async () => {
    const tracker = trackerRef.current;
    if (!tracker || !shareable || !state) return;
    const token = tracker.current();
    if (!navigator?.clipboard?.writeText) {
      setMsg("이 브라우저에서는 복사를 지원하지 않습니다. 아래 미리보기를 직접 복사하세요.");
      return;
    }
    try {
      await navigator.clipboard.writeText(state.brief);
      if (tracker.isCurrent(token)) {
        setMsg("복사됨 — 채팅방이나 메일에 붙여넣으세요.");
      }
    } catch {
      if (tracker.isCurrent(token)) {
        setMsg("복사에 실패했습니다. 아래 미리보기를 직접 복사하세요.");
      }
    }
  };
  const sourceLabel = state ? shareBriefSourceLabel(state.source) : "";
  return (
    <div className="mt-3 border-t border-line pt-3">
      <div className="flex items-center justify-between gap-2">
        <p className="text-(length:--rm-size-control) font-medium">공유 요약</p>
        {sourceLabel && shareable ? (
          <span className="text-(length:--rm-size-small) text-fg-faint">{sourceLabel}</span>
        ) : null}
      </div>
      {state == null ? (
        <div className="mt-2">
          <Button variant="secondary" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => void load()}>
            {busy ? "확인 중" : "공유 요약 보기"}
          </Button>
        </div>
      ) : (
        <>
          {shareable && !editing ? (
            <>
              {state.html ? (
                <div
                  className="minutes-doc share-brief mt-2 max-h-40 overflow-auto rounded-md border border-line bg-surface p-2"
                  dangerouslySetInnerHTML={{ __html: state.html }}
                />
              ) : (
                <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-line bg-surface p-2 text-(length:--rm-size-label) leading-relaxed">
                  {state.brief}
                </pre>
              )}
              <div className="mt-2 flex flex-wrap gap-2">
                <Button variant="secondary" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => void copy()}>
                  요약 복사
                </Button>
                <Button variant="ghost" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => { setDraft(state.brief); setEditing(true); }}>
                  직접 수정
                </Button>
              </div>
            </>
          ) : (
            <div className="mt-2">
              <textarea
                aria-label="공유 요약 직접 입력"
                rows={4}
                value={draft}
                disabled={busy}
                onChange={(event) => setDraft(event.target.value)}
                placeholder="확정·보류 사항과 명시된 담당·기한을 짧게 입력하세요."
                className="w-full rounded-md border border-line bg-surface p-2 text-(length:--rm-size-label) leading-relaxed text-fg outline-none focus-visible:outline-2 focus-visible:outline-brand"
              />
              <div className="mt-2 flex flex-wrap gap-2">
                <Button variant="secondary" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => void save()}>
                  {busy ? "저장 중" : "공유문 저장"}
                </Button>
                {conflict ? (
                  <Button variant="secondary" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => void load(true)}>
                    다시 불러오기
                  </Button>
                ) : null}
                {shareable ? (
                  <Button variant="ghost" size="sm" className="max-sm:h-11 pointer-coarse:min-h-11" disabled={busy} onClick={() => { setDraft(state.brief); setEditing(false); }}>
                    취소
                  </Button>
                ) : null}
              </div>
            </div>
          )}
        </>
      )}
      {msg ? (
        <p role="status" className="mt-2 text-(length:--rm-size-label) leading-snug text-fg-muted">{msg}</p>
      ) : null}
    </div>
  );
}
