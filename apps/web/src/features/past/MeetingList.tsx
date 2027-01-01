// 한 화면의 두 칸 중 목록 칸과 「고른 회의」 노트. 화면 틀(목록 | 노트)과 좁은 화면의 목록↔노트
// 전환(data-view)은 App.tsx가 잡는다. reg 등록 부작용을 위해 ./past-store.ts를 import한다.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { ChevronLeft, Plus, Trash2 } from "lucide-react";
import { Skeleton } from "@astryxdesign/core/Skeleton";
import { flowStore } from "../new/flow-store.ts";
import { RecorderDock } from "../new/RecorderDock.tsx";
import { CaptionPanel } from "./CaptionPanel.tsx";
import { DockOutcome, RecordingCancelButton, RecordingSlot } from "../new/DeviceControls.tsx";
import { DeviceFinishControl, RemoteFinishControl } from "../new/RecordingFinishControls.tsx";
import { useDevice, useDockJoin, useMinutesHandoff, useNoteView, useRecorderDock } from "../new/device-hooks.ts";
import { deleteCap, isFollowerRecording, localNoteBanner, ownsNote, type NoteView } from "../note/device.ts";
import { ACTION_LABEL, deviceNotices, noticeView } from "../new/device-notices.ts";
import { runDeviceAction, SAVE_FAILED_TEXT, saveFailure, showNotice } from "../new/DeviceNotices.tsx";
import { clearLocalNote, confirmNoteAuthor, readLocalNote, writeLocalNote, localNoteStore, type LocalNote } from "../note/local-note.ts";
import { liveStore } from "../../lib/live.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { ensurePrepared, setPrepared } from "../new/prepared.ts";
import { cn } from "../../lib/cn.ts";
import { DangerMenuItem, MenuGroup, OverflowMenu } from "../../ui/overflow-menu.tsx";
import { config } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { reg } from "../../registry.ts";
import { Button } from "../../ui/button.tsx";
import { EmptyState, PaneState } from "../../ui/status.tsx";
import { ReviewTabs, Workspace } from "../workspace/Workspace.tsx";
import { wsStore } from "../workspace/workspace-store.ts";
import { editStore } from "../workspace/edit-store.ts";
import { AudioBar } from "../workspace/AudioBar.tsx";
import { ReviewDialogs } from "../workspace/ReviewDialogs.tsx";
import { bindPlayer } from "../workspace/player-store.ts";
import { resetReviewFor, reviewUi, setTab, useDesktop } from "../workspace/review-ui.ts";
import { isMemoOnly } from "./audio-check.ts";
import { MEETING_PURPOSE_OPTIONS } from "../../lib/meeting-purpose.ts";
import { optionsStore } from "../note/options.ts";
import { InfoRows, NoteMemo } from "../note/NoteInfo.tsx";
import { TitleSuggestions } from "../note/TitleSuggestions.tsx";
import { PROJECT_ETC, bindLocal, bindNote, flushLocalNote, flushNoteInfo, freezeNoteSaves, noteInfoComposing, noteStore, onNoteSaved, retainedNote, setNoteInfo, typeNoteInfo } from "../note/note-store.ts";
import { bucketOf, captionPlaceholder, describeSession } from "../../lib/policy.ts";
import type { Session } from "../../types.ts";
import { hasWork, isListLoadFailure, openDetail, openLanding, openLocal, pastStore, patchSession, setMobileView } from "./past-store.ts";
import { idlePreparingOffer } from "./preparing-adopt.ts";
import { focusNoteTitle, noteFocus, takeNoteFocus } from "./note-announce.ts";
import { DetailHeader } from "./DetailHeader.tsx";
import { BodyNotices, noticeParts, NoticePlace, NotificationStack, splitLead, type NoticeStack } from "./MeetingNotices.tsx";
import { NOTICE_CONTROL, NoticeCard } from "./NoticeCard.tsx";
import { dockAlreadySaysIt, UPLOAD_NOWHERE, uploadNotice } from "./notice-host.ts";
import { OtherAlertsDot } from "./GlobalNotices.tsx";
import { NoteToolbar } from "./NoteToolbar.tsx";
import { MakeMinutesButton } from "./MakeMinutesButton.tsx";
import { FilterBar } from "./FilterBar.tsx";
import { LocalRecordingsPanel } from "./LocalRecordings.ts";
import { SessionList } from "./SessionList.tsx";

/** 「총 N건 중 N건 표시」는 다 보일 때 감춘다. 일부만 보이면 「M / N건」. 그 밖의 문구(검색 결과 없음·오류)는 그대로. */
export function shortListStatus(status: string): string {
  const m = /^총 (\d+)건 중 (\d+)건 표시$/.exec(status);
  if (!m) return status;
  return m[1] === m[2] ? "" : `${m[2]} / ${m[1]}건`;
}

/** 왼쪽 목록 칸. 넓은 화면에서는 늘 보이고, 좁은 화면에서는 노트와 번갈아 보인다. */
export function MeetingList({ showDockOnMobileList }: { showDockOnMobileList: boolean }) {
  const { listStatus, listStale, sessions, loading } = useStore(pastStore);
  const recording = useStore(flowStore, (s) => s.isRecording);

  return (
    <aside
      id="panel-meeting-list"
      aria-label="회의 목록"
      tabIndex={-1}
      className="flex min-h-0 flex-col border-line group-data-[view=detail]:max-lg:hidden lg:sticky lg:top-[var(--app-top)] lg:h-[calc(100dvh-var(--app-top))] lg:border-r"
    >
      {showDockOnMobileList ? null : <div aria-hidden className="order-last h-[calc(4.5rem+env(safe-area-inset-bottom))] shrink-0 lg:hidden" />}
      <div className={cn("border-b border-line p-3",
        !showDockOnMobileList && "max-lg:fixed max-lg:inset-x-0 max-lg:bottom-0 max-lg:z-30 max-lg:border-t max-lg:border-b-0 max-lg:bg-canvas max-lg:pb-[calc(0.75rem+env(safe-area-inset-bottom))] max-lg:shadow-pop",
        recording && "max-lg:hidden",
      )}>
        {/* 이 기기는 녹음을 하나만 한다. 녹음 중에 누르면 그 녹음 노트로 돌아간다. */}
        <Button
          variant="primary"
          size="md"
          className="w-full"
          title={recording ? "이 기기는 녹음 중입니다. 녹음하는 회의로 돌아갑니다." : "새 회의를 준비합니다"}
          onClick={() => void reg.flow.newMeeting()}
        >
          <Plus />
          새 회의
        </Button>
      </div>
      <LocalRecordingsPanel />
      <FilterBar />
      {listStale || isListLoadFailure(listStatus) || sessions.length === 0 && !loading || !shortListStatus(listStatus) ? null : (
        <p role="status" aria-live="polite" className="border-b border-line px-4 py-2 text-(length:--rm-size-label) text-fg-faint tabular-nums">
          {shortListStatus(listStatus)}
        </p>
      )}
      <SessionList />
    </aside>
  );
}

onNoteSaved((_session, saved) => patchSession(saved, true));

noticeParts.kept = (sid) => <TrashedMemo sid={sid} />;

/** 휴지통으로 옮겨진 뒤 화면에 두었던 글: 입력 없이 글로만 보여 복사할 수 있게 한다.
 *  서버에 닿기 전(알림·404 전)에 적은 회의 정보도 함께 보여준다. */
function TrashedMemo({ sid }: { sid: string }) {
  const n = useStore(noteStore);
  const sel = useStore(pastStore).selected;
  const { projectOptions } = useStore(optionsStore);
  const kept = retainedNote(sid);
  const mine = n.sid === sid || !!kept;
  const loaded = !!kept || n.loaded;
  const info = kept?.info ?? n.info;
  const projectOf = (fallback: string): string => {
    if (mine && loaded) {
      if (info.projectValue === PROJECT_ETC) return info.projectEtc.trim();
      if (info.projectValue) return projectOptions.find((p) => p.id === info.projectValue)?.label ?? (info.projectEtc.trim() || info.projectValue);
      if (info.projectEtc.trim()) return info.projectEtc.trim();
      return "";
    }
    return fallback;
  };
  const title = mine && loaded ? info.title : (sel?.title ?? "");
  const venue = mine && loaded ? info.venue : (sel?.venue ?? "");
  const agenda = mine && loaded ? info.agenda : (sel?.agenda ?? "");
  const purpose = mine && loaded ? info.meetingPurpose : (sel?.meeting_purpose ?? "auto");
  const purposeLabel = MEETING_PURPOSE_OPTIONS.find((p) => p.id === purpose)?.label ?? purpose;
  const participants = mine && loaded ? info.participantsText : "";
  const project = projectOf(sel?.project ?? "");
  const texts = (kept?.blocks ?? (n.sid === sid ? n.blocks : [])).map((b) => b.text).filter((t) => t.trim());
  return (
    <div className="px-5 pb-6 sm:px-8">
      <section className="mt-8" aria-label="회의 정보">
        <h2 className="text-(length:--rm-size-control) font-medium text-fg-muted">회의 정보</h2>
        <div className="mt-2 flex flex-col gap-1">
          <p className="text-(length:--rm-size-reading) font-semibold leading-7 text-fg select-text">{title || "제목 없는 회의"}</p>
          {project ? <p className="text-(length:--rm-size-control) leading-6 text-fg select-text">사업·과제: {project}</p> : null}
          {participants ? <p className="text-(length:--rm-size-control) leading-6 text-fg select-text">참석자: {participants}</p> : null}
          {venue ? <p className="text-(length:--rm-size-control) leading-6 text-fg select-text">장소: {venue}</p> : null}
          {agenda ? <p className="whitespace-pre-wrap text-(length:--rm-size-control) leading-6 text-fg select-text">안건: {agenda}</p> : null}
          <p className="text-(length:--rm-size-control) leading-6 text-fg select-text">회의 성격: {purposeLabel}</p>
        </div>
      </section>
      {kept?.kind !== "info" ? <section className="mt-8" aria-label="회의 메모">
        <h2 className="text-(length:--rm-size-control) font-medium text-fg-muted">회의 메모</h2>
        <div className="mt-2 flex flex-col gap-2">
          {texts.length > 0 ? texts.map((t, i) => (
            <p key={i} className="text-(length:--rm-size-reading) leading-7 text-fg select-text">{t}</p>
          )) : <p className="text-(length:--rm-size-control) text-fg-faint">적어 둔 메모가 없습니다.</p>}
        </div>
      </section> : null}
    </div>
  );
}

/** 재생 막대를 노트 맨 아래에 붙이고, 그 높이를 --player-h로 알려 오른쪽 칸이 막대를 비켜 서게 한다. */
function PlayerDock({ sid, hintTotal }: { sid: string; hintTotal: number }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const root = document.documentElement;
    const ro = new ResizeObserver(() => root.style.setProperty("--player-h", `${el.getBoundingClientRect().height}px`));
    ro.observe(el);
    return () => { ro.disconnect(); root.style.removeProperty("--player-h"); };
  }, []);
  return (
    <div ref={ref} className="sticky bottom-0 z-20">
      <AudioBar sid={sid} active hintTotal={hintTotal} />
    </div>
  );
}

function useNoteFocusOnOpen(view: NoteView): void {
  const { pending } = useStore(noteFocus);
  const { mode, sid: boundSid, loaded } = useStore(noteStore);
  const { selected, trashedSid } = useStore(pastStore);
  const kind = view.kind;
  const key = view.kind === "meeting" ? view.sid : view.kind === "local" ? "local" : null;
  const selectedHere = kind === "meeting" && selected?.session_id === key ? selected : null;
  const readOnly = !!selectedHere && (trashedSid === key || selectedHere.status === "deleted" || bucketOf(selectedHere) === "deleted");
  const ready = kind === "local"
    ? mode === "local" && boundSid === null
    : !!selectedHere && (readOnly || (mode === "meeting" && boundSid === key));
  useEffect(() => {
    if (!pending || !key || pending.key !== key || !ready) return;
    let active = true;
    const current = () => {
      if (!active || noteFocus.get().pending?.id !== pending.id || !pending.current()) return false;
      const state = pastStore.get();
      const binding = noteStore.get();
      if (kind === "local") return state.localView && binding.mode === "local" && binding.sid === null;
      if (state.localView || state.viewSid !== key || state.selected?.session_id !== key) return false;
      const readOnlyNow = state.trashedSid === key || state.selected.status === "deleted" || bucketOf(state.selected) === "deleted";
      return readOnlyNow === readOnly && (readOnly || (binding.mode === "meeting" && binding.sid === key));
    };
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target;
      if (target instanceof HTMLElement && (target.id === "note-title" || target.id === "panel-note")) return;
      active = false;
      takeNoteFocus(key, pending.id);
    };
    document.addEventListener("focusin", onFocusIn);
    const stop = focusNoteTitle(current, 200, (target) => {
      if (!current() || document.activeElement !== target || target.getClientRects().length === 0) return false;
      return takeNoteFocus(key, pending.id);
    }, !readOnly);
    return () => {
      active = false;
      stop();
      document.removeEventListener("focusin", onFocusIn);
    };
  }, [pending, kind, key, ready, readOnly, loaded]);
}

function isMemoSplit(selected: Session | null, trashed: boolean): boolean {
  if (!selected || trashed) return false;
  if (selected.status !== "recording" && selected.status !== "preparing") return false;
  return bucketOf(selected) !== "deleted";
}

export function NoteScreen({ showDockOnMobileList }: { showDockOnMobileList: boolean }) {
  const view = useNoteView();
  const device = useDevice();
  const join = useDockJoin();
  const dock = useRecorderDock(device, view, join !== null);
  useEffect(() => { dockAlreadySaysIt.set({ on: dock }); }, [dock]);
  useNoteFocusOnOpen(view);
  const { selected, trashedSid, mobileView, detailError } = useStore(pastStore);
  const desktop = useDesktop();
  const recording = useStore(flowStore, (s) => s.isRecording);
  const sel = view.kind === "meeting" && selected?.session_id === view.sid ? selected : null;
  const recordingHere = recording && !!sel && device.at === "meeting" && device.sid === sel.session_id && !device.backupOf;
  const trashed = !!sel && (trashedSid === sel.session_id || bucketOf(sel) === "deleted");
  const placeholder = captionPlaceholder(sel, { recordingHere, trashed });
  const watching = (desktop || mobileView === "detail") && !detailError && !trashed
    && sel?.status === "recording" && !sel.relay_sealed && !recordingHere;
  const memoSplit = config.captionInput && view.kind === "meeting" && isMemoSplit(sel, trashed);
  return (
    <div
      data-note-sid={view.kind === "meeting" ? view.sid : undefined}
      data-note-view={view.kind}
      className={cn(
        dock && "flex min-h-[calc(100dvh-var(--app-top,0px))] flex-col",
        showDockOnMobileList && "max-lg:min-h-0",
        view.kind === "none" ? "[--note-toolbar-h:0px]" : "[--note-toolbar-h:4rem] lg:[--note-toolbar-h:0px]",
      )}
    >
      <div className={cn(dock && "flex-1", showDockOnMobileList && "max-lg:hidden")}>
        {view.kind === "meeting" ? <PastNote dock={dock} splitCaption={memoSplit
          ? <CaptionPanel key={view.sid} view={view} placeholder={placeholder} watching={watching} /> : null} />
          : view.kind === "local" ? <LocalNote view={view} /> : <Landing dock={dock} />}
      </div>
      {memoSplit || !config.captionInput || view.kind !== "meeting"
        ? null : <CaptionPanel key={view.sid} view={view} placeholder={placeholder} watching={watching} />}
      {dock ? <RecorderDock join={join} /> : <DockOutcome view={view} dock={dock} />}
    </div>
  );
}

function useFocusMemoOnRecord(): void {
  const recording = useStore(flowStore, (s) => s.isRecording);
  const noteMode = useStore(noteStore, (s) => s.mode);
  const noteSid = useStore(noteStore, (s) => s.sid);
  const owns = ownsNote(useDevice(), { mode: noteMode, sid: noteSid });
  const was = useRef(recording);
  useEffect(() => {
    if (recording && !was.current && owns) {
      const rows = document.querySelectorAll<HTMLTextAreaElement>('[data-memo-scope="past"] textarea');
      const last = rows[rows.length - 1];
      if (last) {
        last.focus();
        last.setSelectionRange(last.value.length, last.value.length);
      }
    }
    was.current = recording;
  }, [recording, owns]);
}

function ListReturn() {
  return (
    <button
      type="button"
      aria-label="목록으로"
      onClick={() => setMobileView("list")}
      className="inline-flex size-11 cursor-pointer items-center justify-center rounded-full text-fg hover:bg-hover lg:hidden"
    >
      <ChevronLeft className="size-6" /><OtherAlertsDot current={null} />
    </button>
  );
}

let lastCleared: LocalNote | null = null;

function Landing({ dock }: { dock: boolean }) {
  const { projectOptions } = useStore(optionsStore);
  const { creating, isRecording } = useStore(flowStore);
  const [cleared, setCleared] = useState(() => lastCleared);
  useEffect(() => { void bindNote(null, projectOptions); }, [projectOptions]);
  return (
    <>
      <div className={cn("flex items-center gap-1 px-5 py-3 sm:px-8", !isRecording && "lg:hidden")}>
        <ListReturn />
        {isRecording ? <div className="ml-auto flex items-center gap-1"><RecordingCancelButton /><DeviceFinishControl /></div> : null}
      </div>
      {cleared ? (
        <NoticePlace>
          <NoticeCard tone="neutral" role="status" title="이 기기에 적은 내용을 지웠습니다" actions={(
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => {
              const waiting = !!cleared.owner && !!deviceNotices.get().items[cleared.owner];
              writeLocalNote(waiting ? cleared : { ...cleared, owner: undefined });
              lastCleared = null;
              setCleared(null);
              void openLocal();
            }}>되돌리기</Button>
          )} />
        </NoticePlace>
      ) : null}
      <EmptyState
        className="min-h-[60vh]"
        title={creating ? "새 회의를 만드는 중입니다" : "회의를 고르세요"}
        body={creating || !dock ? undefined : "목록에서 회의를 고르거나, 아래에서 바로 녹음을 시작하세요."}
      />
    </>
  );
}

function LocalNote({ view }: { view: NoteView }) {
  const n = useStore(noteStore);
  const link = useStore(liveStore).link;
  const device = useDevice();
  const active = useStore(localNoteStore, (s) => s.active);
  const owned = useStore(localNoteStore, (s) => s.owned);
  const audioSource = useStore(flowStore, (s) => s.audioSource);
  const held = useStore(flowStore, (s) => s.held);
  const notices = useStore(deviceNotices).items;
  const uploadHeld = useStore(uploadNotice);
  const saveFailedKey = useStore(saveFailure, (f) => f.key);
  const holder = held ? notices[held.key] : undefined;
  const banner = localNoteBanner({
    link,
    phase: device.at === "local" ? device.phase : "preparing",
    waitsForRecording: owned,
    sending: device.at === "local" && !!device.sending,
    blocking: holder && noticeView(holder).needsPerson ? { key: holder.key, label: holder.meeting.label || holder.what } : null,
    uploading: audioSource === "upload",
  });
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { void bindLocal(); }, [active]);
  useFocusMemoOnRecord();
  const cap = deleteCap(null, device, view);
  const upload = async () => {
    setBusy(true);
    setMsg("");
    try {
      confirmNoteAuthor();
      const sid = await ensurePrepared();
      if (sid) await openDetail(sid);
      else setMsg("아직 서버에 연결되지 않았습니다. 연결되면 다시 눌러 주세요.");
    } finally { setBusy(false); }
  };
  const clear = () => {
    flushLocalNote();
    lastCleared = readLocalNote();
    clearLocalNote();
    openLanding();
  };
  const loose = Object.values(notices).filter((x) => x.meeting.sid == null && noticeView(x).needsPerson);
  const localRecording = device.at === "local" && device.phase === "recording" && getNativeBridge()?.localRecording;
  const bannerOn = !localRecording && link !== "net" && link !== "down" && !loose.some((x) => x.key === banner.noticeKey);
  const roomOrder = [...loose.map((x) => `device:${x.key}`), ...(uploadHeld.sid === UPLOAD_NOWHERE ? ["upload"] : []), ...(bannerOn ? ["banner"] : [])];
  const roomNotices: NoticeStack = {
    order: roomOrder,
    render: (key: string) => {
      if (key === "upload") {
        return (
          <NoticeCard
            tone={uploadHeld.tone}
            role={uploadHeld.tone === "danger" ? "alert" : "status"}
            title={splitLead(uploadHeld.text).title}
            desc={splitLead(uploadHeld.text).desc}
            noMake
            quiet={<Button variant="ghost" size="sm" className={NOTICE_CONTROL} onClick={() => uploadNotice.set({ sid: null, tone: "warn", text: "" })}>닫기</Button>}
          />
        );
      }
      if (key === "banner") {
        return (
          <NoticeCard
            tone="warn"
            role="status"
            title={splitLead(banner.lines[0]).title}
            desc={<>
              {[splitLead(banner.lines[0]).desc, ...banner.lines.slice(1), msg].filter(Boolean).map((line, i) => <span key={i} className="mt-1 block first:mt-0">{line}</span>)}
            </>}
            noMake
            actions={banner.upload ? (
              <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={busy || link !== "up"} onClick={() => void upload()}>지금 올리기</Button>
            ) : banner.noticeKey && notices[banner.noticeKey] ? (
              <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => showNotice(banner.noticeKey!)}>녹음 안내 보기</Button>
            ) : undefined}
          />
        );
      }
      const row = loose.find((x) => `device:${x.key}` === key);
      if (!row) return null;
      const v = noticeView(row);
      const copy = splitLead(v.body);
      const acts = v.actions.filter((a) => a !== "discard" && a !== "open");
      return (
        <NoticeCard
          tone={v.tone}
          role={v.tone === "danger" ? "alert" : "status"}
          title={copy.title}
          desc={[row.meeting.label, copy.desc, saveFailedKey === row.key ? SAVE_FAILED_TEXT : ""].filter(Boolean).join(" · ")}
          noMake
          actions={acts.length ? acts.map((a) => (
            <Button key={a} variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => runDeviceAction(row.key, a)}>{ACTION_LABEL[a]}</Button>
          )) : undefined}
          quiet={v.actions.includes("discard") ? (
            <Button variant="danger" size="sm" className={NOTICE_CONTROL} onClick={() => runDeviceAction(row.key, "discard")}>{ACTION_LABEL.discard}</Button>
          ) : undefined}
        />
      );
    },
  };
  return (
    <>
      <NoteToolbar
        navigation={<ListReturn />}
        title={(
          <input
            id="note-title"
            data-info-field="title"
            onCompositionStart={() => noteInfoComposing("title", true)}
            onCompositionEnd={() => noteInfoComposing("title", false)}
            aria-label="회의명"
            placeholder="제목 없는 회의"
            maxLength={200}
            autoComplete="off"
            disabled={!n.loaded}
            value={n.info.title}
            onChange={(ev) => typeNoteInfo("title", ev.target)}
            onBlur={flushNoteInfo}
            className="w-full min-w-0 bg-transparent max-lg:min-h-11 type-title tracking-tight text-fg placeholder:text-fg-faint outline-none"
          />
        )}
        actions={<>
          <TitleSuggestions title={n.info.title} disabled={!n.loaded} onApply={suggestion => {
            setNoteInfo({ title: suggestion });
            flushNoteInfo();
          }} />
          {cap.via === "cancel-recording" ? <><RecordingCancelButton /><RecordingSlot view={view} /></> : <OverflowMenu variant="ghost">
            <MenuGroup label="자세히" first>
              {cap.via === "clear-local" ? (
                <DangerMenuItem onSelect={clear}><Trash2 />이 기기에 적은 내용 지우기</DangerMenuItem>
              ) : (<>
                <DangerMenuItem disabled><Trash2 />이 기기에 적은 내용 지우기</DangerMenuItem>
                {cap.via === "none" ? <p className="px-2 pb-1.5 text-(length:--rm-size-label) leading-snug text-fg-muted">{cap.reason}</p> : null}
              </>)}
            </MenuGroup>
          </OverflowMenu>}
        </>}
      />
      <div className="flex flex-col gap-2 border-b border-line px-5 py-3 sm:px-8">
        {n.mode === "local" ? <InfoRows mode="inline" /> : null}
      </div>
      {roomNotices.order.length ? <NoticePlace><NotificationStack notices={roomNotices} /></NoticePlace> : null}
      {n.mode === "local" ? <NoteMemo /> : null}
    </>
  );
}

function DetailPending() {
  return (
    <>
      <div className="flex items-center gap-1 border-b border-line px-5 py-3 sm:px-8 lg:hidden">
        <button
          type="button"
          aria-label="목록으로"
          onClick={() => setMobileView("list")}
          className="inline-flex size-11 cursor-pointer items-center justify-center rounded-full text-fg hover:bg-hover"
        >
          <ChevronLeft className="size-6" /><OtherAlertsDot current={null} />
        </button>
      </div>
      <div
        role="status"
        aria-live="polite"
        aria-label="회의를 불러오는 중입니다"
        className="astryx-workspace flex flex-col gap-3 px-5 py-5 sm:px-8"
      >
        <Skeleton height={30} width="55%" index={0} />
        <Skeleton height={14} width="40%" index={1} />
        <Skeleton height={14} width="70%" index={2} />
        <div className="mt-2 flex flex-col gap-2">
          <Skeleton height={18} width="30%" index={3} />
          <Skeleton height={14} index={4} />
          <Skeleton height={14} width="85%" index={5} />
        </div>
        <span className="sr-only">회의를 불러오는 중입니다.</span>
      </div>
    </>
  );
}

export function PastNote({ dock = false, splitCaption = null }: { dock?: boolean; splitCaption?: ReactNode }) {
  const device = useDevice();
  const { selected, trashedSid, mobileView, detailError, viewSid } = useStore(pastStore);
  const { projectOptions } = useStore(optionsStore);
  const ws = useStore(wsStore());
  const desktop = useDesktop();
  const editing = useStore(editStore(), (s) => s.open);
  const wsVisible = ws.visible;
  const handoff = useMinutesHandoff(viewSid);
  const memoCount = useStore(noteStore, (s) => s.blocks.filter((b) => b.text.trim()).length);
  useFocusMemoOnRecord();
  const trashed = !!selected && (trashedSid === selected.session_id || bucketOf(selected) === "deleted" || selected.status === "deleted");
  const editable = !trashed && selected && bucketOf(selected) !== "deleted" && selected.status !== "deleted" ? selected : null;
  const selectedSid = selected?.session_id ?? null;
  // 휴지통 띠가 걸린 동안은 묶음을 풀지 않는다(화면에 둔 글이 지워지지 않게). 묶인 방·예약된 저장은
  // 그 자리에서 얼린다(살아있는 재시도가 복원된 회의에 옛 글을 쓰지 않게).
  useEffect(() => {
    if (trashed && selectedSid) {
      freezeNoteSaves(selectedSid);
      if (noteStore.get().sid !== selectedSid) void bindNote(null, projectOptions);
      return;
    }
    if (!trashed) void bindNote(editable, projectOptions);
  }, [editable, projectOptions, trashed, selectedSid]);
  // 회의를 바꾸면 보기 상태(전환 단추·펼침)를 처음으로 돌린다.
  useEffect(() => { resetReviewFor(selectedSid); }, [selectedSid]);
  const detailShown = desktop || mobileView === "detail";
  // 편집 중에는 재생기를 감춘다(편집기·저장 줄과 겹치지 않게).
  const playerOn = !!selected && detailShown && !trashed && !editing && !dock
    && selected.status !== "preparing" && selected.status !== "recording" && !isMemoOnly(selected);
  const playerSid = playerOn ? selectedSid : null;
  // 메모를 고칠 수 없는 회의(휴지통 등)에서는 「메모」 단추가 없으니 회의록으로 되돌린다.
  useEffect(() => { if (!editable && reviewUi.get().tab === "memo") setTab("doc"); }, [editable]);
  const playbackReady = selected?.playback_ready === true;
  const recoveryId = selected?.device_recovery?.candidate_id;
  useEffect(() => { bindPlayer(playerSid, { playbackReady, recoveryId }); }, [playerSid, playbackReady, recoveryId]);
  if (!selected) {
    if (detailError && viewSid) {
      const recordingThis = device.at === "meeting" && device.sid === viewSid && device.phase === "recording";
      return (
        <>
          {/* 좁은 화면에서는 목록이 가려지므로 오류 화면에도 「목록으로」를 둔다(DetailHeader와 같은 자리·동작). */}
          <div className={cn("flex items-center gap-1 border-b border-line px-5 py-3 sm:px-8", !recordingThis && "lg:hidden")}>
            <button
              type="button"
              aria-label="목록으로"
              onClick={() => setMobileView("list")}
              className="inline-flex size-11 cursor-pointer items-center justify-center rounded-full text-fg hover:bg-hover"
            >
              <ChevronLeft className="size-6" /><OtherAlertsDot current={null} />
            </button>
            {recordingThis ? <div className="ml-auto flex items-center gap-1"><RecordingCancelButton /><DeviceFinishControl /></div> : null}
          </div>
          {config.guest ? (
            <PaneState kind="empty">게스트 계정은 회의 내용을 볼 수 없습니다. 녹음은 그대로 할 수 있습니다.</PaneState>
          ) : <NoticePlace>
            <NoticeCard
              tone="danger"
              role="alert"
              title="회의를 불러오지 못했습니다"
              desc={detailError.replace(/^회의를 불러오지 못했습니다:?\s*/, "") || undefined}
              actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => void openDetail(viewSid)}>다시 불러오기</Button>}
            />
          </NoticePlace>}
        </>
      );
    }
    if (viewSid) return <DetailPending />;
    return <PaneState kind="loading">회의를 불러오는 중입니다.</PaneState>;
  }
  if (selected.session_id !== viewSid) return <DetailPending />;
  const bare = !wsVisible && !hasWork(selected) && !trashed && !handoff && !isFollowerRecording(device, selected) && !dock;
  const bareMake = bare && selected.status !== "preparing" ? <MakeMinutesButton session={selected} failed={false} size="sm" /> : null;
  const adoptSid = bare ? idlePreparingOffer(selected, device, dock) : null;
  const adoptAction = adoptSid ? (
    <Button
      variant="secondary"
      size="sm"
      className={NOTICE_CONTROL}
      onClick={() => {
        setPrepared(adoptSid, selected?.note_revision ?? "");
        requestAnimationFrame(() => {
          document.querySelector<HTMLElement>("[data-record-start]")?.focus({ preventScroll: true });
        });
      }}
    >
      이 기기에서 녹음하기
    </Button>
  ) : null;
  const view = { kind: "meeting", sid: selected.session_id } satisfies NoteView;
  // 회의록·진행이 보이는 회의는 메모를 오른쪽 칸(폰은 「메모」 단추)에 둔다. 녹음 중·준비 중 회의는 메모가 주인공이라
  // (폰 녹음 중 PC가 메모를 쓰는 흐름) 머리글 아래에 그대로 둔다. 정보 줄은 머리글에 늘 펼쳐져 있다.
  const review = !trashed && wsVisible && selected.status !== "recording" && selected.status !== "preparing";
  const localRecording = device.at === "meeting" && device.sid === selected.session_id && device.phase === "recording";
  return (
    <>
      <DetailHeader
        slot={localRecording ? <RecordingSlot view={view} /> : editable && !handoff ? (
          <RemoteFinishControl key={`${selected.session_id}:${selected.note_revision ?? ""}`} selected={editable} visible={detailShown} />
        ) : null}
      />
      {review && !editing ? <ReviewTabs memoEnabled={!!editable} memoCount={memoCount} /> : null}
      {wsVisible && !trashed && !editing ? null : <BodyNotices make={bareMake} empty={bare ? { tone: "neutral", title: describeSession(selected, flowStore.get().shortConfirmSec).replace(/\.$/, ""), desc: adoptSid ? "아직 녹음 전입니다. 이 기기에서 녹음을 시작하거나 녹음 파일을 올려 회의록을 만들 수 있습니다." : undefined, action: adoptAction ?? bareMake } : null} />}
      {trashed ? <TrashedMemo sid={selected.session_id} /> : splitCaption ? (
        <div
          data-memo-split
          className="mx-auto grid w-full grid-cols-1 has-[[data-caption-panel]]:xl:grid-cols-[minmax(0,3fr)_minmax(280px,2fr)]"
        >
          <div className="min-w-0">
            <NoteMemo />
          </div>
          <div className="min-w-0 border-line has-[[data-caption-panel]]:border-t has-[[data-caption-panel]]:xl:border-l has-[[data-caption-panel]]:xl:border-t-0">
            {splitCaption}
          </div>
        </div>
      ) : editable && !review ? <NoteMemo /> : null}
      <Workspace memoEnabled={review && !!editable} />
      <ReviewDialogs />
      {playerSid ? <PlayerDock sid={playerSid} hintTotal={selected.duration_seconds ?? 0} /> : null}
    </>
  );
}
