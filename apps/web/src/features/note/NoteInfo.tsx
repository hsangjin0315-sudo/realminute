import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { useRef, useState, type ReactNode } from "react";
import { motion, useReducedMotion } from "motion/react";
import { CalendarDays, ClipboardList, Briefcase, MapPin, MessagesSquare, Redo2, Undo2, SlidersHorizontal, Users } from "lucide-react";
import { MEETING_PURPOSE_OPTIONS } from "../../lib/meeting-purpose.ts";
import { normalizeSpeechLanguage } from "../../lib/speech-languages.ts";
import { languageChips, headerLanguageDisabledReason, resolveHeaderSpeechLanguage } from "../../lib/speech-lang-pick.ts";
import { SpeechLanguagePicker } from "../../ui/SpeechLanguagePicker.tsx";
import { ApiError, errMsg } from "../../lib/api.ts";
import { useStore } from "../../lib/store.ts";
import { formatSessionWhen, viewOnly } from "../../lib/policy.ts";
import { Button } from "../../ui/button.tsx";
import { Input, Select, Textarea } from "../../ui/field.tsx";
import { Popover, PopoverContent, PopoverTrigger } from "../../ui/overlay.tsx";
import { Badge, Dot, NoticeRetry, PaneState } from "../../ui/status.tsx";
import {
  EMPTY_PROJECT_OPTION_LABEL,
  PRIVATE_PROJECT_OPTION_LABEL,
  authorChoiceOptions,
  hasNoCompanySearch,
  requiresReferenceConsent,
  listedChoice,
  loadProjectOptions,
  referenceConsentMode,
  saveReferenceConsent,
  type ReferenceConsentMode,
} from "./options.ts";
import { optionsStore } from "./options.ts";
import { has } from "../../lib/config.ts";
import { RecSetupSheet } from "../new/RecSetupSheet.tsx";
import { MemoEditor } from "../new/MemoEditor.tsx";
import { combineSaveText } from "./save-state.ts";
import { AttendeePicker } from "./AttendeePicker.tsx";
import { PARTICIPANTS_PLANNED } from "./info-sync.ts";
import { Ring, useFieldHolders } from "../presence/presence.tsx";
import { useTypingLocks } from "../presence/typing.ts";
import { cn } from "../../lib/cn.ts";
import { pastStore, patchSession } from "../past/past-store.ts";
import { editOp, editStore } from "../workspace/edit-store.ts";
import { latestChangeByRow, undoInfoChange, type InfoRowId } from "../workspace/info-adapter.ts";
import { fetchSession } from "../workspace/workspace-store.ts";
import { wikiPrivateRefused } from "../workspace/wiki-private.ts";
import { PROJECT_ETC, canEditNoteSpeechLanguage, flushNoteInfo, noteInfoComposing, noteMemo, noteStore, retryNoteLoad, setNoteInfo, typeNoteInfo } from "./note-store.ts";

type InfoMode = "view" | "edit" | "inline";

/** AI가 바꾼 줄 옆의 되돌리기(↶) / 다시 적용(↷) 아이콘 단추. 글자 설명은 두지 않는다. */
export function RowUndo({ row }: { row: InfoRowId }) {
  const selected = useStore(pastStore).selected;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const change = latestChangeByRow(selected?.info_changes)[row];
  if (!selected || viewOnly(selected) || !change) return null;
  const applied = change.state === "applied";
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      await undoInfoChange(selected.session_id, change.id, applied ? "undo" : "redo");
      const fresh = await fetchSession(selected.session_id);
      if (fresh) patchSession(fresh);
    } catch (err) {
      if (err instanceof ApiError && err.data?.block === "wiki_published") wikiPrivateRefused(selected.session_id);
      setError(errMsg(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <button
        type="button"
        aria-label={applied ? "되돌리기" : "다시 적용"}
        title={applied ? "되돌리기" : "다시 적용"}
        disabled={busy}
        onClick={() => void go()}
        className="inline-flex size-11 shrink-0 cursor-pointer items-center justify-center rounded-full text-fg-muted hover:bg-hover hover:text-fg disabled:opacity-45 sm:size-8 [&_svg]:size-4"
        data-testid={`info-undo-${row}`}
      >
        {applied ? <Undo2 /> : <Redo2 />}
      </button>
      {error ? <span role="alert" className="min-w-0 flex-1 text-(length:--rm-size-label) leading-snug text-danger">되돌리지 못했습니다: {error} 다시 시도해 주세요.</span> : null}
    </>
  );
}

/** 값 칸 하나 + (AI가 바꾼 줄이면) 되돌리기 아이콘. */
function Cell({ row, mode, children }: { row: InfoRowId; mode: InfoMode; children: ReactNode }) {
  return (
    <div className="flex items-start gap-1">
      <div className="min-w-0 flex-1">{children}</div>
      {mode === "edit" ? null : <RowUndo row={row} />}
    </div>
  );
}

function PlannedParticipants() {
  return (
    <div className="flex flex-wrap items-center gap-2 px-2.5 pb-1 text-(length:--rm-size-label) leading-snug text-fg-muted" data-testid="participants-planned">
      <Badge tone="warn">예정</Badge>
      <span className="min-w-0 flex-1">지난 회의 명단입니다. 오늘 참석자만 남겨 주세요.</span>
      <Button size="sm" variant="secondary" onClick={() => setNoteInfo({ participantsStatus: "" })}>명단 확인</Button>
    </div>
  );
}

export const AGENDA_BOX = "max-h-48 overflow-y-auto";

export const ReadValue = ({ text, className }: { text: string; className?: string }) => (
  <span className={cn("block min-h-8 border border-transparent px-2.5 py-[3px] text-(length:--rm-size-control) leading-6 whitespace-pre-wrap wrap-anywhere", text ? "text-fg" : "text-fg-faint", className)}>
    {text || "—"}
  </span>
);

function InfoMetadataItem({ icon, label, fieldId, children }: {
  icon: ReactNode; label: string; fieldId?: string; children: ReactNode;
}) {
  return (
    <MetadataListItem
      icon={icon}
      label={label}
      style={{ fontSize: "var(--rm-size-label)", minHeight: "var(--info-row-height)", whiteSpace: "nowrap" }}
      id={fieldId ? `${fieldId}-label` : undefined}
      className={fieldId ? "cursor-text" : undefined}
      onClick={fieldId ? (event) => event.currentTarget.ownerDocument.getElementById(fieldId)?.focus() : undefined}
    >
      {children}
    </MetadataListItem>
  );
}

function ActiveRecChip({ text, name }: { text: string; name: string }) {
  return (
    <span role="status" title={text} className="ml-auto inline-flex min-w-0 max-w-[50%] shrink-0 items-center gap-1.5 rounded-full border border-danger/25 bg-rec-soft px-1.5 py-1 text-(length:--rm-size-label) font-medium text-fg sm:px-2.5">
      <Dot tone="rec" pulse />
      <span className="inline-flex min-w-0 items-center gap-1">
        <span className="shrink-0">녹음 중</span>
        {name ? (
          <>
            <span aria-hidden className="shrink-0">·</span>
            <span className="min-w-0 truncate">{name}</span>
          </>
        ) : null}
      </span>
    </span>
  );
}

export function InfoRows({ mode, activeRec }: { mode: InfoMode; activeRec?: { text: string; name: string } | null }) {
  const n = useStore(noteStore);
  const { projectOptions, projectLoadError, access } = useStore(optionsStore);
  const selected = useStore(pastStore).selected;
  const e = useStore(editStore());
  const eop = editOp();
  const info = n.info;
  const off = !n.loaded;
  const holders = useFieldHolders();
  const lock = useTypingLocks();
  const d = e.info;
  const edit = mode === "edit" && !!d;
  const inline = mode === "inline";
  const when = selected ? formatSessionWhen(selected) : "";
  const projectText = (info.projectValue === PROJECT_ETC ? info.projectEtc.trim()
    : projectOptions.find((p) => p.id === info.projectValue)?.label ?? (info.projectEtc.trim() || (info.projectValue && selected?.project) || ""))
    || (access ? PRIVATE_PROJECT_OPTION_LABEL : "");
  const set = (patch: Parameters<typeof eop.setInfo>[0]) => eop.setInfo(patch, e.generation);
  const locked = viewOnly(selected);
  const input = edit || inline;
  const projectValue = edit ? d.projectValue : info.projectValue;
  const projectInput = input && !(access && edit);
  const unlistedProject = !!projectValue && projectValue !== PROJECT_ETC && !projectOptions.some((p) => p.id === projectValue);
  return (
    <MetadataList
      label={{ width: "clamp(4.25rem, 20vw, 5.5rem)" }}
      className={cn(
        "astryx-workspace py-1 [--info-row-height:2rem] [&_dd]:min-w-0 [&_dt]:self-start [&_dt_svg]:size-4 [&_dt_svg]:text-fg-faint",
        input && "max-sm:[--info-row-height:2.75rem] [&_textarea]:py-[3px] [&_textarea]:leading-6 max-sm:[&_textarea]:py-[9px]",
      )}
      onBlur={inline ? flushNoteInfo : undefined}
    >
      <InfoMetadataItem icon={<CalendarDays />} label="일시" fieldId={edit ? "info-edit-date" : undefined}>
        {edit ? (
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <div className="flex flex-wrap items-center gap-x-2">
              <Input quiet id="info-edit-date" aria-labelledby="info-edit-date-label" type="date" className="w-auto" value={d.date} readOnly={locked} onChange={(ev) => set({ date: ev.target.value })} />
              <span className="flex flex-wrap items-center gap-1">
                <Input quiet type="time" aria-label="시작 시각" className="w-auto" value={d.timeStart} readOnly={locked} onChange={(ev) => set({ timeStart: ev.target.value })} />
                <span aria-hidden className="text-fg-faint">~</span>
                <Input quiet type="time" aria-label="끝 시각" className="w-auto" value={d.timeEnd} readOnly={locked} onChange={(ev) => set({ timeEnd: ev.target.value })} />
              </span>
            </div>
            {activeRec ? <ActiveRecChip text={activeRec.text} name={activeRec.name} /> : null}
          </div>
        ) : (
          <Cell row="when" mode={mode}>
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="min-w-0 flex-1 tabular-nums" data-testid="info-when"><ReadValue text={when} /></span>
              {activeRec ? <ActiveRecChip text={activeRec.text} name={activeRec.name} /> : null}
            </div>
          </Cell>
        )}
      </InfoMetadataItem>
      <InfoMetadataItem icon={<MapPin />} label="장소" fieldId={input ? "note-venue" : undefined}>
        {edit ? (
          <Input quiet id="note-venue" aria-labelledby="note-venue-label" maxLength={200} autoComplete="off" placeholder="장소" value={d.venue} readOnly={locked} onChange={(ev) => set({ venue: ev.target.value })} />
        ) : inline ? (
          <Ring field="info:venue" holders={holders}>
            <Input
              quiet
              id="note-venue"
              aria-labelledby="note-venue-label"
              data-info-field="venue"
              {...lock("info:venue")}
              onCompositionStart={() => noteInfoComposing("venue", true)}
              onCompositionEnd={() => noteInfoComposing("venue", false)}
              maxLength={200}
              autoComplete="off"
              disabled={off}
              placeholder="장소"
              value={info.venue}
              onChange={(ev) => typeNoteInfo("venue", ev.target)}
            />
          </Ring>
        ) : <Cell row="venue" mode={mode}><ReadValue text={info.venue.trim()} /></Cell>}
      </InfoMetadataItem>
      <InfoMetadataItem icon={<Users />} label="참석자" fieldId={input ? "note-participants" : undefined}>
        {edit ? (
          <Textarea quiet id="note-participants" aria-labelledby="note-participants-label" rows={1} placeholder="기관: 이름, 이름" value={d.participantsText} readOnly={locked} onChange={(ev) => set({ participantsText: ev.target.value })} />
        ) : inline ? (
          <Ring field="info:participants" holders={holders}>
            <Textarea
              quiet
              id="note-participants"
              aria-labelledby="note-participants-label"
              data-info-field="participantsText"
              {...lock("info:participants")}
              onCompositionStart={() => noteInfoComposing("participantsText", true)}
              onCompositionEnd={() => noteInfoComposing("participantsText", false)}
              rows={1}
              disabled={off}
              placeholder="기관: 이름, 이름"
              value={info.participantsText}
              onChange={(ev) => {
                typeNoteInfo("participantsText", ev.target);
                if (noteStore.get().info.participantsStatus) setNoteInfo({ participantsStatus: "" });
              }}
            />
          </Ring>
        ) : <Cell row="participants" mode={mode}><ReadValue text={info.participantsText.trim()} /></Cell>}
        {input ? (
          <div className="px-2.5 pb-1">
            <AttendeePicker
              key={JSON.stringify([selected?.session_id, selected?.note_revision, n.sid, edit ? e.generation : null])}
              text={edit ? d.participantsText : info.participantsText}
              revision={JSON.stringify([info.participantsText, info.participantsStatus, edit ? e.infoBase?.participantsText : null])}
              sessionId={selected?.session_id ?? n.sid}
              title={edit ? d.title : info.title}
              disabled={locked || (edit ? e.busy || e.resetPending : off)}
              apply={(text, expected) => {
                const latest = noteStore.get();
                const selectedNow = pastStore.get().selected;
                if (latest.sid !== n.sid || selectedNow?.session_id !== selected?.session_id
                  || selectedNow?.note_revision !== selected?.note_revision) return false;
                if (edit) {
                  const current = editStore().get();
                  if (!current.open || current.sid !== e.sid || current.generation !== e.generation || current.busy
                    || current.resetPending || current.info?.participantsText !== expected.text
                    || JSON.stringify([latest.info.participantsText, latest.info.participantsStatus, current.infoBase?.participantsText])
                      !== expected.revision) return false;
                  set({ participantsText: text });
                } else {
                  if (!latest.loaded || latest.info.participantsText !== expected.text
                    || JSON.stringify([latest.info.participantsText, latest.info.participantsStatus, null]) !== expected.revision) return false;
                  setNoteInfo({ participantsText: text, participantsStatus: "" });
                  flushNoteInfo();
                }
                return true;
              }}
            />
          </div>
        ) : null}
        {!edit && !viewOnly(selected) && info.participantsStatus === PARTICIPANTS_PLANNED ? <PlannedParticipants /> : null}
      </InfoMetadataItem>
      <InfoMetadataItem icon={<ClipboardList />} label="안건" fieldId={input ? "note-agenda" : undefined}>
        {edit ? (
          <Textarea quiet id="note-agenda" aria-labelledby="note-agenda-label" rows={1} maxLength={4000} className={AGENDA_BOX} placeholder="안건" value={d.agenda} readOnly={locked} onChange={(ev) => set({ agenda: ev.target.value })} />
        ) : inline ? (
          <Ring field="info:agenda" holders={holders}>
            <Textarea quiet id="note-agenda" aria-labelledby="note-agenda-label" data-info-field="agenda" rows={1} maxLength={4000} className={AGENDA_BOX} disabled={off} placeholder="안건" {...lock("info:agenda")}
              onCompositionStart={() => noteInfoComposing("agenda", true)} onCompositionEnd={() => noteInfoComposing("agenda", false)}
              value={info.agenda} onChange={(ev) => typeNoteInfo("agenda", ev.target)} />
          </Ring>
        ) : <Cell row="agenda" mode={mode}><ReadValue className={AGENDA_BOX} text={info.agenda.trim()} /></Cell>}
      </InfoMetadataItem>
      <InfoMetadataItem icon={<Briefcase />} label="사업·과제" fieldId={projectInput ? "note-project" : undefined}>
        {projectInput ? (
          <Ring field="info:project" holders={holders}>
            <Select quiet id="note-project" aria-labelledby="note-project-label" disabled={locked || (inline && off)}
              value={projectValue}
              className={cn(!projectValue && !access && "[&_select]:text-fg-faint")}
              onChange={(ev) => (edit ? set({ projectValue: ev.target.value }) : setNoteInfo({ projectValue: ev.target.value }))}>
              <option value="">{access ? PRIVATE_PROJECT_OPTION_LABEL : EMPTY_PROJECT_OPTION_LABEL}</option>
              {projectOptions.map((p) => (
                <option key={p.id} value={p.id}>{p.label}</option>
              ))}
              {unlistedProject ? <option value={projectValue}>{info.projectEtc.trim() || selected?.project || projectValue}</option> : null}
              {!access ? <option value={PROJECT_ETC}>기타 직접 입력</option>
                : projectValue === PROJECT_ETC ? <option value={PROJECT_ETC}>{`${PRIVATE_PROJECT_OPTION_LABEL} (${info.projectEtc.trim()})`}</option> : null}
            </Select>
            {projectLoadError ? <p role="alert" className="mt-1 text-(length:--rm-size-label) text-fg-muted">{projectLoadError} <NoticeRetry onRetry={() => void loadProjectOptions()}>다시 불러오기</NoticeRetry></p> : null}
            {projectValue === PROJECT_ETC && !access ? (
              <Input
                quiet
                id="note-project-etc"
                data-info-field={inline ? "projectEtc" : undefined}
                {...(inline ? lock("info:project") : {})}
                onCompositionStart={inline ? () => noteInfoComposing("projectEtc", true) : undefined}
                onCompositionEnd={inline ? () => noteInfoComposing("projectEtc", false) : undefined}
                className="mt-1"
                maxLength={200}
                autoComplete="off"
                disabled={inline && off}
                placeholder="직접 입력"
                readOnly={locked}
                value={edit ? d.projectEtc : info.projectEtc}
                onChange={(ev) => (edit ? set({ projectEtc: ev.target.value }) : typeNoteInfo("projectEtc", ev.target))}
              />
            ) : null}
          </Ring>
        ) : <Cell row="project" mode={mode}><ReadValue text={projectText} /></Cell>}
      </InfoMetadataItem>
    </MetadataList>
  );
}

export function HeaderSpeechLanguagePopover() {
  const { selected } = useStore(pastStore);
  const note = useStore(noteStore);
  const reduced = useReducedMotion();
  const [open, setOpen] = useState(false);
  const openedByPointer = useRef(false);
  const heading = useRef<HTMLSpanElement>(null);
  const saved = normalizeSpeechLanguage(selected?.speech_language);
  const [lang, setLang] = useState(saved);
  if (!selected || selected.status === "preparing" || selected.status === "recording") return null;
  const ready = note.sid === selected.session_id && note.loaded;
  const editable = canEditNoteSpeechLanguage(selected.session_id);
  const effective = resolveHeaderSpeechLanguage(note.info.speechLanguage, saved);
  const disabledReason = headerLanguageDisabledReason(ready);
  const unavailableReason = ready && !editable
    ? "이 회의의 대화 언어 변경을 지원하지 않습니다. 언어를 바꾸려면 운영자에게 문의해 주세요."
    : null;
  const onOpenChange = (next: boolean) => {
    if (next) setLang(effective);
    setOpen(next);
  };
  return (
    <div className="inline-flex h-8 items-center gap-1 max-sm:h-11 pointer-coarse:min-h-11">
      <span id="header-past-trigger-label" className="inline-flex select-none items-center gap-1 text-(length:--rm-size-label) font-medium text-fg-muted">
        <MessagesSquare aria-hidden className="size-3.5" />
        <span>대화 언어</span>
      </span>
      {disabledReason ? <span id="header-past-trigger-reason" className="sr-only">{disabledReason}</span> : null}
      {unavailableReason ? <span id="header-past-language-unavailable" className="sr-only">{unavailableReason}</span> : null}
      <Popover open={open} onOpenChange={onOpenChange}>
        <PopoverTrigger asChild>
          <button type="button" disabled={!ready} title={disabledReason ?? unavailableReason ?? undefined} aria-describedby={disabledReason ? "header-past-trigger-reason" : unavailableReason ? "header-past-language-unavailable" : undefined} onClickCapture={(event) => { openedByPointer.current = event.detail > 0; }} aria-labelledby="header-past-trigger-label header-past-trigger-val" className="inline-flex h-8 cursor-pointer items-center rounded-md px-2 text-(length:--rm-size-label) font-semibold text-fg hover:bg-hover max-sm:h-11 max-sm:min-w-11 pointer-coarse:min-h-11 pointer-coarse:min-w-11">
            <span id="header-past-trigger-val">{languageChips(effective).join(" · ")}</span>
          </button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-72 max-w-[calc(100vw-2rem)] p-3"
          onOpenAutoFocus={(event) => {
            if (!openedByPointer.current || !heading.current) return;
            event.preventDefault();
            heading.current.focus({ preventScroll: true });
          }}
        >
          <motion.div initial={reduced ? false : { opacity: 0, y: -4, scale: 0.98 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 32 }}>
            <span ref={heading} tabIndex={-1} id="header-past-speech-lang-label" className="select-none text-(length:--rm-size-label) font-semibold text-fg outline-none">대화 언어</span>
            {editable ? (
              <>
                <div className="mt-1">
                  <SpeechLanguagePicker id="header-past-speech-lang" labelledBy="header-past-speech-lang-label" value={lang} onChange={setLang} />
                </div>
                <Button variant="primary" size="sm" className="mt-2.5 w-full max-sm:h-11 pointer-coarse:min-h-11"
                  disabled={lang === effective}
                  onClick={() => {
                    if (!canEditNoteSpeechLanguage(selected.session_id)) return;
                    setNoteInfo({ speechLanguage: lang });
                    flushNoteInfo();
                    setOpen(false);
                  }}
                >저장</Button>
              </>
            ) : (
              <p className="mt-2 text-(length:--rm-size-label) text-fg-muted">{unavailableReason ?? disabledReason}</p>
            )}
          </motion.div>
        </PopoverContent>
      </Popover>
    </div>
  );
}

export function InfoSettingsPopover() {
  const n = useStore(noteStore);
  const holders = useFieldHolders();
  const reduced = useReducedMotion();
  const [open, setOpen] = useState(false);
  const openedByPointer = useRef(false);
  const heading = useRef<HTMLParagraphElement>(null);
  const [recordingSetupOpen, setRecordingSetupOpen] = useState(false);
  const [savingConsent, setSavingConsent] = useState(false);
  const [consentError, setConsentError] = useState("");
  const consentSaveGen = useRef(0);
  const { authorListing } = useStore(optionsStore);
  const info = n.info;
  const authorChoices = authorChoiceOptions(authorListing, info.authorModel);
  const authorModel = listedChoice(authorListing, info.authorModel);
  const selectedChoice = authorListing?.choices.find((c) => c.id === authorModel);
  const writerPlaces = selectedChoice?.sends_to ?? [];
  const noCompanySearch = hasNoCompanySearch(authorListing, authorModel);
  const consentMode = referenceConsentMode(authorListing, writerPlaces);
  const showReferenceConsent = consentMode === "always"
    || requiresReferenceConsent(authorListing, authorModel) && !noCompanySearch && writerPlaces.length > 0;
  const off = !n.loaded;
  const handleConsentChange = async (mode: ReferenceConsentMode) => {
    const consentGen = ++consentSaveGen.current;
    setSavingConsent(true);
    setConsentError("");
    try {
      await saveReferenceConsent(writerPlaces, mode);
      if (consentSaveGen.current !== consentGen) return;
      setSavingConsent(false);
    } catch {
      if (consentSaveGen.current !== consentGen) return;
      setConsentError("사내 자료 권한을 저장하지 못했습니다. 다시 시도해 주세요.");
      setSavingConsent(false);
    }
  };
  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            onClickCapture={(event) => { openedByPointer.current = event.detail > 0; }}
            className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md px-2 text-(length:--rm-size-label) font-medium text-fg-muted hover:bg-hover hover:text-fg max-sm:h-11 pointer-coarse:min-h-11"
          ><SlidersHorizontal aria-hidden className="size-3.5" />세부 설정</button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="w-72 max-w-[calc(100vw-2rem)] p-3"
          onOpenAutoFocus={(event) => {
            if (!openedByPointer.current || !heading.current) return;
            event.preventDefault();
            heading.current.focus({ preventScroll: true });
          }}
        >
          <motion.div initial={reduced ? false : { opacity: 0, y: -4, scale: 0.98 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 32 }}>
            <p ref={heading} tabIndex={-1} className="mb-2 text-(length:--rm-size-label) font-semibold text-fg outline-none">세부 설정</p>
            <div onBlur={flushNoteInfo} className="flex flex-col gap-2">
              <span className="flex min-w-0 flex-1 flex-col gap-1">
                <label htmlFor="note-purpose" className="text-(length:--rm-size-label) text-fg-muted">회의 성격</label>
                <Select quiet id="note-purpose" disabled={off} value={info.meetingPurpose} onChange={(e) => setNoteInfo({ meetingPurpose: e.target.value })}>
                  {MEETING_PURPOSE_OPTIONS.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
                </Select>
              </span>
              <span className="flex min-w-0 flex-1 flex-col gap-1">
                <label htmlFor="note-author-model" className="text-(length:--rm-size-label) text-fg-muted">작성 모델</label>
                <Ring field="info:model" holders={holders}>
                  <Select quiet id="note-author-model" title={authorChoices.find((a) => a.id === authorModel)?.title} disabled={off} value={authorModel} onChange={(e) => setNoteInfo({ authorModel: e.target.value })}>
                    {authorChoices.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
                  </Select>
                </Ring>
              </span>
              {showReferenceConsent ? (
                <span className="flex min-w-0 flex-1 flex-col gap-1">
                  <label htmlFor="note-reference-consent" className="text-(length:--rm-size-label) text-fg-muted">사내 자료</label>
                  <Select
                    quiet
                    id="note-reference-consent"
                    disabled={off || savingConsent}
                    value={consentMode}
                    onChange={(e) => {
                      const next = e.target.value;
                      if (next === "ask" || next === "always") void handleConsentChange(next);
                    }}
                  >
                    <option value="ask">매번 확인</option>
                    <option value="always">다시 묻지 않기</option>
                  </Select>
                  <p className="text-(length:--rm-size-label) text-fg-muted">보내는 곳: {writerPlaces.join(", ")}</p>
                  {consentError ? <p role="alert" className="text-(length:--rm-size-label) text-danger">{consentError}</p> : null}
                </span>
              ) : null}
              {noCompanySearch ? (
                <p data-reference-search="none" className="text-(length:--rm-size-label) text-fg-muted">사내 자료 검색 없음</p>
              ) : null}
              {has("app-header") ? null : (
                <Button variant="ghost" size="sm" onClick={() => {
                  setOpen(false);
                  flushNoteInfo();
                  setRecordingSetupOpen(true);
                }}>
                  녹음 설정
                </Button>
              )}
            </div>
          </motion.div>
        </PopoverContent>
      </Popover>
      {has("app-header") ? null : <RecSetupSheet open={recordingSetupOpen} onOpenChange={setRecordingSetupOpen} />}
    </>
  );
}

/** 메모만. 저장 안 된 글 경고와 메모 편집기(이 노트 하나에만 둔다: 같은 편집기를 두 곳에 그리지 않는다). */
export function NoteMemo({ className }: { className?: string }) {
  const n = useStore(noteStore);
  const selected = useStore(pastStore).selected;
  return (
    <div className={cn("px-5 pb-6 sm:px-8", className)}>
      {!n.loaded && n.inputsError ? (
        <PaneState kind="error" className="mt-3 px-0" onRetry={() => void retryNoteLoad()}>{n.inputsError}</PaneState>
      ) : null}
      <MemoEditor
        blocks={n.blocks}
        ops={noteMemo}
        saveStateText={n.loaded ? combineSaveText(n.infoMsg, n.memoMsg) : (n.inputsError || "메모를 불러오는 중입니다.")}
        scope="past"
        coeditLine={n.remoteDeleteMsg}
        disabled={!n.loaded}
        readOnly={n.sid === selected?.session_id && viewOnly(selected)}
      />
    </div>
  );
}
