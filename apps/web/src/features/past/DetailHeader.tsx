// 선택한 회의 머리글. 옛 화면의 openDetail 상세 채우기와 상세 버튼 바인딩을 옮겼다.
import { useSend } from "../note/press.ts";
import { OtherAlertsDot } from "./GlobalNotices.tsx";
import { useState, type ReactNode } from "react";
import {
  Terminal,
  ArchiveRestore, ChevronLeft, AudioLines, BookOpenCheck, History,
  FilePenLine, Lock, PencilLine, Repeat, Scissors, ShieldCheck, Trash2,
} from "lucide-react";
import { WIKI_FEATURES, config, has } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { liveStore } from "../../lib/live.ts";
import { otherEditorNames } from "../../lib/live-core.ts";
import { bucketOf, viewOnly, WORKING_STAGES, sessionOwner } from "../../lib/policy.ts";
import { findVersion } from "../../lib/format.ts";
import { Button } from "../../ui/button.tsx";
import { Dot } from "../../ui/status.tsx";
import { RecordingCancelButton } from "../new/DeviceControls.tsx";
import { NoteToolbar } from "./NoteToolbar.tsx";
import { DangerMenuItem, MenuGroup, MenuItem, OverflowMenu } from "../../ui/overflow-menu.tsx";
import {
  pastStore,
  restoreSession,
  retryDetail,
  setMobileView,
  isLive,
} from "./past-store.ts";
import { flowStore } from "../new/flow-store.ts";
import { repeatPastIntoNew } from "../new/flow.ts";
import { useDevice } from "../new/device-hooks.ts";
import { deleteCap } from "../note/device.ts";
import { TRASH_TITLE_CLASS, trashTitleText } from "./trash-title.ts";
import type { Session } from "../../types.ts";
import { flushNoteInfo, noteInfoComposing, noteStore, setNoteInfo, typeNoteInfo } from "../note/note-store.ts";
import { TitleSuggestions } from "../note/TitleSuggestions.tsx";
import { DeleteMenuItem } from "./DeleteDialog.tsx";
import { TrimDialog } from "./TrimDialog.tsx";
import { DeveloperDialog } from "./DeveloperDialog.tsx";
import { openTrim } from "./trim-store.ts";
import { HeaderSpeechLanguagePopover, InfoRows, InfoSettingsPopover, RowUndo } from "../note/NoteInfo.tsx";
import { Ring, useFieldHolders } from "../presence/presence.tsx";
import { useTypingLocks } from "../presence/typing.ts";
import { ExportPopover } from "../workspace/ExportPopover.tsx";
import { editBlockReason, oldVersionNotice, traceKinds } from "../workspace/review-gate.ts";
import { WorkStatus } from "../workspace/WorkProgress.tsx";
import { editOp, editStore } from "../workspace/edit-store.ts";
import { wsOp, wsStore } from "../workspace/workspace-store.ts";
import { reflectWiki } from "../workspace/reflect-wiki.ts";
import { accessStore } from "../access/access-store.ts";
import { AccessDialog } from "../access/AccessDialog.tsx";
import { ApprovalDialog } from "../access/ApprovalDialog.tsx";
import { rebuildChoices, type rebuildRecommendation } from "./rebuild-recommendation.ts";

function MoreMenu({ s, canTranscribe, canWrite, recommended, busy, onOpenAccess, onOpenApproval, onOpenDeveloper }: {
  s: Session; canTranscribe: boolean; canWrite: boolean;
  recommended: ReturnType<typeof rebuildRecommendation> | null; busy: boolean;
  onOpenAccess?: () => void; onOpenApproval?: () => void; onOpenDeveloper: () => void;
}) {
  const device = useDevice();
  const send = useSend(s.session_id, s.author_model);
  const cap = deleteCap(s, device, { kind: "meeting", sid: s.session_id });
  const noteLoaded = useStore(noteStore, (n) => n.sid === s.session_id && n.loaded);
  const recording = useStore(flowStore, (f) => f.isRecording);
  const ws = useStore(wsStore());
  const op = wsOp();
  const here = ws.sid === s.session_id;
  const hasDoc = here && (!!ws.docHtml || !!ws.docRaw);
  const record = here ? findVersion(ws.versionIndex, ws.currentVersion) : undefined;
  const traces = hasDoc && has("traces") ? traceKinds(record) : [];
  const showConfirm = WIKI_FEATURES && hasDoc && !ws.confirmed && ws.mayConfirm;
  const showWiki = has("wiki-menu") && hasDoc;
  const accessOn = useStore(accessStore, (a) => a.mode === "on");
  const rebuildItems = canTranscribe || canWrite;
  return (
    <OverflowMenu focusFallback="meeting-more" variant="ghost">
      {rebuildItems ? (
        <MenuGroup label="다시 만들기" first>
          {canTranscribe ? (
            <MenuItem disabled={busy} onSelect={() => void retryDetail({ operation: "transcript_only" })}>
              <AudioLines />{send.label("녹취록 다시 전사", { write: false })}
              {recommended?.transcribe ? <><Dot tone="danger" className="ml-auto" /><span className="sr-only">추천</span></> : null}
            </MenuItem>
          ) : null}
          {canWrite ? (
            <MenuItem disabled={busy} onSelect={() => void retryDetail({ operation: "author_only" })}>
              <FilePenLine />{send.label("회의록 다시 작성", { voice: false })}
              {recommended?.write ? <><Dot tone="danger" className="ml-auto" /><span className="sr-only">추천</span></> : null}
            </MenuItem>
          ) : null}
          {canTranscribe ? (
            <MenuItem disabled={busy} onSelect={() => void openTrim(s.session_id)}>
              <Scissors />녹음 끝부분 자르기
            </MenuItem>
          ) : null}
        </MenuGroup>
      ) : null}
      <MenuGroup label="자세히" first={!rebuildItems}>
        <MenuItem
          disabled={recording}
          title={recording ? "녹음 중에는 사용할 수 없습니다" : "제목·장소·참석자·안건·사업·회의 성격·대화 언어·공유 대상을 새 회의에 넣습니다. 참석자는 예정으로 표시됩니다"}
          onSelect={() => repeatPastIntoNew(s, noteLoaded ? noteStore.get().info : undefined, noteLoaded)}
        >
          <Repeat />이 정보로 새 회의
        </MenuItem>
        {/* 「검토 보고」(검토 모델의 완료 메시지)는 내렸다. 나중에 「검토가 고친 곳」으로 대체한다. */}
        {traces.map((t) => (
          <MenuItem key={t.kind} asChild>
            <a href={`/api/meetings/minutes/trace?session_id=${encodeURIComponent(s.session_id)}&version=${encodeURIComponent(String(ws.currentVersion))}&kind=${t.kind}`}>
              <History />{t.label}
            </a>
          </MenuItem>
        ))}
        {showConfirm ? (
          <MenuItem
            title={ws.autoPublish
              ? "이 판본을 최종본으로 표시하고 위키 등록을 함께 요청합니다(회의당 한 번)."
              : "이 판본을 최종본으로 표시합니다(회의당 한 번)."}
            onSelect={() => void op.onConfirmOpen()}
          >
            <BookOpenCheck />확정
          </MenuItem>
        ) : null}
        {showWiki ? (
          <MenuItem disabled={ws.wikiBtnDisabled} title={ws.wikiBtnTitle || undefined} onSelect={() => void reflectWiki()}>
            <BookOpenCheck />{ws.wikiBtnLabel}
          </MenuItem>
        ) : null}
        {accessOn && onOpenAccess ? (
          <MenuItem onSelect={onOpenAccess}>
            <Lock />접근 권한
          </MenuItem>
        ) : null}
        {accessOn && hasDoc && onOpenApproval ? (
          <MenuItem onSelect={onOpenApproval}>
            <ShieldCheck />필수 승인
          </MenuItem>
        ) : null}
        {config.developer ? (
          <MenuItem onSelect={onOpenDeveloper}>
            <Terminal />개발자 정보
          </MenuItem>
        ) : null}
        {cap.via === "trash" ? (
          <DeleteMenuItem key={s.session_id} sid={s.session_id} title={s.title ?? ""} />
        ) : cap.via === "none" && cap.reason ? (<>
          <DangerMenuItem disabled title={cap.reason}>
            <Trash2 />삭제
          </DangerMenuItem>
          <p className="px-2 pb-1.5 text-(length:--rm-size-label) leading-snug text-fg-muted">{cap.reason}</p>
        </>) : null}
      </MenuGroup>
    </OverflowMenu>
  );
}

const KEEP_WORDS = "저장하지 못한 글은 이 화면에 남아 있습니다. 창을 닫거나 다른 회의를 열기 전에 복사해 두세요. 권한을 다시 받으면 새로고침해 주세요.";

function lockedText(lost: "view" | "none" | null): string {
  if (lost === "none") return `이 회의를 볼 권한이 없어졌습니다. ${KEEP_WORDS}`;
  return `열람 권한만 있어 이 회의는 고칠 수 없습니다.${lost ? ` ${KEEP_WORDS}` : ""}`;
}

export function DetailHeader({ slot }: { slot?: ReactNode } = {}) {
  const { selected, retrying, trashedSid, accessLost } = useStore(pastStore);
  const accessOn = useStore(accessStore, (a) => a.mode === "on");
  const [accessOpen, setAccessOpen] = useState(false);
  const [developerSid, setDeveloperSid] = useState("");
  const [approvalOpen, setApprovalOpen] = useState(false);
  const bucket = bucketOf(selected);
  const deleted = selected?.status === "deleted" || bucket === "deleted";
  const noteInfo = useStore(noteStore);
  const ws = useStore(wsStore());
  const e = useStore(editStore());
  const eop = editOp();
  const sid = selected?.session_id;
  const device = useDevice();
  const live = useStore(liveStore);
  const holders = useFieldHolders();
  const lock = useTypingLocks();
  const liveRow = live.sessions[sid ?? ""];
  const liveActive = liveRow?.status === "recording" ? liveRow : null;
  const selfActive = selected?.status === "recording" ? selected : null;
  const activeSrc = liveActive ?? selfActive;
  const localMain = device.at === "meeting" && device.sid === sid && device.phase === "recording" && !device.backupOf;
  const localRecording = device.at === "meeting" && device.sid === sid && device.phase === "recording";
  const finishRequested = liveRow?.recording_finish_requested ?? selected?.recording_finish_requested;
  const activeQuiet = !localMain || !activeSrc || !!activeSrc.paused || !!activeSrc.recording_stalled || !!activeSrc.relay_sealed;
  const activeRecName = activeQuiet ? "" : ((liveActive?.owner_name ?? selected?.owner_name) ?? "").trim();
  const activeRec = activeQuiet || !activeSrc ? null : { text: activeRecName ? `녹음 중 · ${activeRecName}` : "녹음 중", name: activeRecName };
  if (!selected) return null;
  // 보고 있던 회의가 휴지통으로 옮겨졌다: 노트는 읽기 전용이고 저장 재시도는 멈춘다. 복원하면 다시 고칠 수 있다.
  const movedToTrash = deleted && trashedSid === selected.session_id;
  const here = ws.sid === sid;
  const hasDoc = here && (!!ws.docHtml || !!ws.docRaw);
  const editing = e.open && e.sid === sid;
  const stage = here ? ws.lastJobStage || ws.lastFetchStage : "";
  const coEditors = !editing && sid ? otherEditorNames(live.presence, sid, live.me?.screen) : [];
  const editBlock = editBlockReason({
    currentVariant: ws.currentVariant, currentVersion: ws.currentVersion, latestVersion: ws.versionIndex?.current_version, stage,
    coEditors,
  });
  const oldNotice = !deleted && hasDoc && !editing
    ? oldVersionNotice(ws.currentVersion, ws.versionIndex?.current_version)
    : "";

  const editable = !deleted && noteInfo.sid === sid;
  const readOnly = viewOnly(selected);
  const { canTranscribe, canWrite, recommended } = rebuildChoices(selected, { deleted, confirmed: here && !!ws.confirmed });
  const busy = retrying || editing || isLive(selected) || WORKING_STAGES.has(stage) || stage === "awaiting_answer";
  const title = editing && e.info ? e.info.title : noteInfo.info.title;
  const nav = (
    <button
      type="button"
      aria-label="목록으로"
      onClick={() => setMobileView("list")}
      className="inline-flex size-11 cursor-pointer items-center justify-center rounded-full text-fg hover:bg-hover lg:hidden"
    >
      <ChevronLeft className="size-6" /><OtherAlertsDot current={sid ?? null} />
    </button>
  );
  const titleNode = !deleted && noteInfo.sid === sid ? (
    <div className="flex min-w-0 items-start gap-1">
      <Ring field="info:title" holders={holders} className="min-w-0 flex-1">
        <div className={!editing ? "max-lg:overflow-x-auto max-lg:[scrollbar-width:none]" : undefined}>
          <div className={!editing ? "max-lg:grid max-lg:w-max max-lg:min-w-full" : undefined}>
            {!editing ? (
              <span aria-hidden className="invisible col-start-1 row-start-1 whitespace-pre pr-1 type-title tracking-tight lg:hidden">
                {title || "제목 없는 회의"}
              </span>
            ) : null}
            <input
              id="note-title"
              data-info-field={editing ? undefined : "title"}
              readOnly={readOnly}
              {...(editing ? {} : lock("info:title"))}
              onCompositionStart={() => noteInfoComposing("title", true)}
              onCompositionEnd={() => noteInfoComposing("title", false)}
              aria-label="회의명"
              title={title}
              placeholder="제목 없는 회의"
              maxLength={200}
              autoComplete="off"
              disabled={!noteInfo.loaded}
              value={title}
              onChange={(ev) => (editing ? eop.setInfo({ title: ev.target.value }, e.generation) : typeNoteInfo("title", ev.target))}
              onBlur={editing ? undefined : flushNoteInfo}
              className="col-start-1 row-start-1 w-full min-w-0 bg-transparent max-lg:min-h-11 type-title tracking-tight text-fg placeholder:text-fg-faint outline-none"
            />
          </div>
        </div>
      </Ring>
      {editing || readOnly ? null : <RowUndo row="title" />}
      <TitleSuggestions title={title} disabled={readOnly || !noteInfo.loaded} onApply={suggestion => {
        if (editing) eop.setInfo({ title: suggestion }, e.generation);
        else { setNoteInfo({ title: suggestion }); flushNoteInfo(); }
      }} />
    </div>
  ) : (
    <h1 title={trashTitleText(selected.title)} className={TRASH_TITLE_CLASS}>{trashTitleText(selected.title)}</h1>
  );
  const actionsNode = deleted ? (
    movedToTrash ? null : (
      <Button variant="primary" size="md" onClick={() => void restoreSession(selected.session_id)}>
        <ArchiveRestore />복원
      </Button>
    )
  ) : (<>
    {localRecording && !finishRequested ? <RecordingCancelButton /> : null}
    {accessOn && (localRecording || activeSrc) ? (
      <Button
        variant="ghost"
        size="icon"
        aria-label="접근 권한"
        title="접근 권한"
        onClick={() => setAccessOpen(true)}
      >
        <Lock />
      </Button>
    ) : null}
    {hasDoc && !editing ? (
      <Button
        variant="ghost"
        size="icon"
        aria-label="편집"
        disabled={!!editBlock}
        title={editBlock || "편집"}
        aria-describedby={oldNotice ? "old-version-note" : undefined}
        onClick={() => void eop.start()}
      >
        <PencilLine />
      </Button>
    ) : null}
    {hasDoc || selected.transcribe_status === "completed" || (here && ws.transcript.status === "ready") ? <ExportPopover meetingDate={selected.meeting_date} transcriptOnly={!hasDoc} /> : null}
    {!localRecording && !activeSrc ? (
      <MoreMenu
        s={selected}
        canTranscribe={canTranscribe}
        canWrite={canWrite}
        recommended={recommended}
        busy={busy}
        onOpenAccess={() => setAccessOpen(true)}
        onOpenApproval={() => setApprovalOpen(true)}
        onOpenDeveloper={() => setDeveloperSid(selected.session_id)}
      />
    ) : null}
    {slot}
  </>);

  const owner = selected.status === "recording" || liveRow?.status === "recording" ? "" : sessionOwner(selected);
  const issuer = hasDoc ? ws.docIssuer : "";
  const ownerNode = issuer || owner ? (
    <span className="flex flex-wrap gap-x-3 gap-y-1 text-(length:--rm-size-label) wrap-anywhere text-fg-muted">
      {issuer ? <span>{`작성: ${issuer}`}</span> : null}
      {owner ? (
        <span>{`${selected.status === "preparing" ? "준비한 사람" : selected.recording_source === "upload" ? "올린 사람" : "녹음한 사람"}: ${owner}`}</span>
      ) : null}
    </span>
  ) : null;

  return (
    <>
      <NoteToolbar navigation={nav} title={titleNode} actions={actionsNode} />
      <div className="flex flex-col gap-2 border-b border-line px-5 py-3 sm:px-8">
      {editable ? <InfoRows mode={editing ? "edit" : hasDoc || readOnly ? "view" : "inline"} activeRec={activeRec} /> : null}
      {editable && readOnly ? <p role="status" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{lockedText(accessLost?.sid === sid ? accessLost.left : null)}</p> : null}
      {oldNotice ? <p id="old-version-note" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{oldNotice} {editBlock}</p> : null}
      {!deleted && selected.trim_info?.end_formatted ? (
        <p className="text-(length:--rm-size-label) leading-snug text-fg-muted">{`녹음은 ${selected.trim_info.end_formatted}까지만 전사합니다. 원본은 그대로 있습니다.`}</p>
      ) : null}
      {deleted ? ownerNode : <WorkStatus sid={selected.session_id} owner={ownerNode} settings={editable && !editing && !readOnly ? <span className="inline-flex flex-wrap items-center gap-1"><HeaderSpeechLanguagePopover key={selected.session_id} /><InfoSettingsPopover /></span> : null} />}
      </div>
      {deleted ? null : <TrimDialog sid={selected.session_id} />}
      {developerSid === selected.session_id && !deleted ? <DeveloperDialog sid={developerSid} onClose={() => setDeveloperSid("")} /> : null}
      {accessOn && !deleted ? (
        <>
          <AccessDialog
            open={accessOpen}
            onOpenChange={setAccessOpen}
            sessionId={selected.session_id}
            title={title || undefined}
            currentVersion={hasDoc ? ws.versionIndex?.current_version : undefined}
          />
          {hasDoc ? (
            <ApprovalDialog
              open={approvalOpen}
              onOpenChange={setApprovalOpen}
              sessionId={selected.session_id}
              version={ws.currentVersion ?? "current"}
            />
          ) : null}
        </>
      ) : null}
    </>
  );
}
