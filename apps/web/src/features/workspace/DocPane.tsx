import { useSend } from "../note/press.ts";
import { useMinutesHandoff } from "../new/device-hooks.ts";
import { useEffect, useRef, type Ref } from "react";
import { Toolbar } from "@astryxdesign/core/Toolbar";
import { WIKI_FEATURES } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { cn } from "../../lib/cn.ts";
import { Button } from "../../ui/button.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { stripHeaderDuplicates } from "./minutes-strip.ts";
import { infoDirty } from "./info-adapter.ts";
import { fmtSpoken } from "./player-core.ts";
import { pastStore } from "../past/past-store.ts";
import { isSilentAudio } from "../past/audio-check.ts";
import { MakeMinutesButton, minutesBasis } from "../past/MakeMinutesButton.tsx";
import { attentionCount, NotificationStack, useMeetingNotices } from "../past/MeetingNotices.tsx";
import { useNoticeHost } from "../past/notice-host.ts";
import { wsOp, wsStore, wikiNotice } from "./workspace-store.ts";
import { canFinalizeReceived, viewOnly } from "../../lib/policy.ts";
import { QuestionFields } from "./QuestionFields.tsx";
import { editOp, editStore } from "./edit-store.ts";
import { MinutesEditor } from "./MinutesEditor.tsx";
import { Materials } from "./Materials.tsx";
import { AUDIO_ARRIVAL_PHASES, effectiveEmptyStage, emptyNote } from "./review-gate.ts";
import { useReviewUi } from "./review-ui.ts";
import { playFrom, playerStore } from "./player-store.ts";
import { findTimestamps } from "./transcript.ts";

/** 회의록 글 속 시각 표시(`[12:34]`·`00:12:34`)를 누르면 그 시점부터 듣는 칩으로 바꾼다. 녹음 길이를 넘는 값은 시각이 아닌 것으로 보고 건드리지 않는다. */
export function chipifyTimestamps(root: HTMLElement, maxSec: number): void {
  if (!(maxSec > 0)) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const el = (n as Text).parentElement;
    if (!el || el.closest("a, button, code, pre, script, style, .ts-chip")) continue;
    if (findTimestamps((n as Text).data).some((h) => h.sec <= maxSec)) nodes.push(n as Text);
  }
  for (const node of nodes) {
    const text = node.data;
    const frag = document.createDocumentFragment();
    let from = 0;
    for (const hit of findTimestamps(text)) {
      if (hit.sec > maxSec) continue;
      if (hit.start > from) frag.append(text.slice(from, hit.start));
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "ts-chip";
      chip.dataset.sec = String(hit.sec);
      chip.setAttribute("aria-label", `${fmtSpoken(hit.sec)} 지점부터 듣기`);
      chip.title = "이 시점부터 듣기";
      chip.textContent = hit.text;
      frag.append(chip);
      from = hit.end;
    }
    frag.append(text.slice(from));
    node.replaceWith(frag);
  }
}

/** 서버가 정리한 회의록 HTML. 시각 표시는 칩이 되어 누르면 재생 위치가 옮겨진다. */
function MinutesHtml({ html, maxSec }: { html: string; maxSec: number }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { if (ref.current) chipifyTimestamps(ref.current, maxSec); }, [html, maxSec]);
  return (
    <div
      ref={ref}
      className="minutes-doc mx-auto"
      onClick={(e) => {
        const chip = (e.target as HTMLElement).closest<HTMLElement>(".ts-chip");
        if (chip) playFrom(Number(chip.dataset.sec));
      }}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}

export function DocPane({ ref }: { ref?: Ref<HTMLDivElement> }) {
  const s = useStore(wsStore());
  const ui = useReviewUi();
  const handoff = useMinutesHandoff(s.sid);
  const playerPhase = useStore(playerStore, (p) => p.phase);
  const playerDuration = useStore(playerStore, (p) => p.duration);
  const sel = useStore(pastStore, (p) => p.selected);
  const e = useStore(editStore());
  const eop = editOp();
  const editing = e.open && e.sid === s.sid;
  const saveBlockedByErrors = e.errors.length > 0;
  const saveBlockedByArchive = e.archiveReview !== null && !e.archiveReview.applied;
  const saveUnchanged = e.text === e.original && !infoDirty(e.info, e.infoBase);
  const locked = sel?.session_id === s.sid && viewOnly(sel);
  const saveDisabled = locked || e.busy || e.resetPending || saveBlockedByArchive || saveUnchanged || saveBlockedByErrors;
  let saveReason = "";
  if (locked) saveReason = "이 회의를 고칠 권한이 없습니다.";
  else if (saveBlockedByErrors) saveReason = e.errors[0] ?? "";
  else if (e.resetPending) saveReason = "새 원문을 읽은 뒤 저장할 수 있습니다.";
  else if (saveBlockedByArchive) saveReason = "보관 원문을 적용한 뒤 저장할 수 있습니다.";
  else if (saveUnchanged) saveReason = "고친 내용이 없습니다.";
  const hasDoc = !!s.docHtml || !!s.docRaw;
  const stage = s.lastJobStage || s.lastFetchStage;
  // 「회의록 만들기」는 아직 아무 일도 없었거나·취소됐거나·실패한 회의에만 낸다. 전사 분량 확인·양식 확인 같은 갈림길은 그 안내가 맡는다.
  const emptyStage = effectiveEmptyStage(stage, s.recovery?.phase);
  const empty = emptyNote(emptyStage, !!s.transcriptCheck, !!sel && isSilentAudio(sel));
  const receivedOnly = !!sel && sel.session_id === s.sid && canFinalizeReceived(sel);
  const audioPending = !receivedOnly && AUDIO_ARRIVAL_PHASES.has(s.recovery?.phase ?? "");
  const send = useSend(s.sid, sel?.session_id === s.sid ? sel?.author_model : undefined);
  const needsAi = send.noAi && emptyStage === "transcript_completed";
  const make = empty.offerMake && !needsAi && !audioPending && minutesBasis(sel) ? <MakeMinutesButton session={sel} failed={empty.failed} size="sm" /> : null;
  const notices = useMeetingNotices();
  const trashed = sel?.status === "deleted" || sel?.status_bucket === "deleted";
  const hosting = !!sel && sel.session_id === s.sid && !editing && !trashed;
  useNoticeHost(s.sid, hosting, attentionCount(notices.order));
  const waitingDevice = !!handoff && (!emptyStage || emptyStage === "idle");
  const emptyNotice = hasDoc || waitingDevice ? null : { tone: empty.failed ? "warn" as const : "neutral" as const, title: needsAi ? "회의록을 쓰려면 작성 AI를 고르세요" : empty.body.replace(/\.$/, ""), action: make };
  // 시각 칩을 만들 상한: 녹음 길이를 아는 만큼. 들을 음성이 없으면 칩을 만들지 않는다.
  const maxSec = playerPhase === "missing" ? 0 : Math.max(playerDuration, sel?.duration_seconds ?? 0);
  const html = s.docHtml;
  const asRaw = s.docFailed || !html;

  return (
    <div ref={ref} className={cn("min-w-0", ui.tab !== "doc" && !editing && "max-lg:hidden")}>
      {editing ? <div className={cn(
        "z-[5] border-b border-line bg-canvas px-3 py-2 sm:px-4",
        e.sharedDrafts.length === 0 && !e.archiveReview && "lg:sticky lg:top-[calc(var(--app-top)+var(--tabs-h,0px))]",
      )}>
        <div className="astryx-workspace">
        <Toolbar
            label="회의록 동작"
            size="sm"
            startContent={<>
              <p className="text-(length:--rm-size-control) font-medium text-fg">v{e.base} 고치는 중</p>
              <Segmented
                label="원문·미리보기 전환"
                className="xl:hidden"
                value={e.pane}
                onChange={(v) => eop.setPane(v)}
                options={[
                  { value: "source", label: "원문" },
                  { value: "preview", label: "미리보기" },
                ]}
              />
            </>}
            endContent={<>
              {e.shared ? <Button variant="ghost" size="sm" disabled={locked || e.busy || e.resetPending}
                onClick={() => void eop.restoreSaved()}>저장된 v{e.base}으로 되돌리기</Button> : null}
              <Button variant="ghost" size="sm" disabled={locked || (e.busy && !e.resetPending)} onClick={() => eop.cancel()}>{e.shared ? "닫기 · 고친 본문은 남음" : "취소"}</Button>
              <Button
                variant="primary"
                size="sm"
                disabled={saveDisabled}
                title={saveBlockedByErrors ? "형식에 맞지 않는 곳을 먼저 고치세요."
                  : `고친 내용을 새 판본으로 남기고 ${WIKI_FEATURES ? "목록 제목·위키" : "목록 제목"}에 반영합니다. HWPX는 내보내기에서 따로 만드세요.`}
                onClick={() => void eop.backfill()}
              >
                {e.busy ? "저장하는 중" : "저장"}
              </Button>
            </>}
          />
          {saveDisabled && (locked || !e.busy) && saveReason ? <p className="mt-1 text-right text-(length:--rm-size-label) leading-snug text-fg-muted">{saveReason}</p> : null}
        </div>
      </div> : null}
      <div className="px-5 pt-4 pb-8 sm:px-8">
        {editing ? <MinutesEditor /> : (<>
        {hosting ? (
          <div className="notice-slot mx-auto mb-6 empty:hidden">
            <NotificationStack notices={notices} make={hasDoc || waitingDevice || s.docError ? null : make} empty={emptyNotice} />
          </div>
        ) : null}
        {hasDoc ? (asRaw ? (
          <pre className="mx-auto max-w-[72ch] whitespace-pre-wrap font-mono text-(length:--rm-size-control) leading-relaxed">{s.docRaw}</pre>
        ) : (
          <MinutesHtml html={stripHeaderDuplicates(html)} maxSec={maxSec} />
        )) : null}
        <Materials />
        </>)}
        <div className="mt-8 flex flex-col gap-1 text-(length:--rm-size-label) text-fg-faint">
          {WIKI_FEATURES && s.confirmLine && !s.confirmFailed ? <p>{s.confirmLine}</p> : null}
          {WIKI_FEATURES ? (
            <WikiLine />
          ) : null}
          {WIKI_FEATURES && s.wikiApprovable ? (
            <WikiApproveForm />
          ) : null}
        </div>
      </div>
    </div>
  );
}

function WikiLine() {
  const notice = wikiNotice(useStore(wsStore()));
  if (!notice || notice.alert) return null;
  return <p role="status">{notice.line}</p>;
}

/** 옛 화면의 renderWikiApprove·onWikiApprove. needs_confirm일 때 그린다(질문이 없어도 승인 가능). */
function WikiApproveForm() {
  const s = useStore(wsStore());
  const op = wsOp();
  const hasQs = s.wikiApproveQs.length > 0;
  return (
    <div className="flex flex-col gap-3 pt-1">
      <p className="text-(length:--rm-size-control)">위키에 반영하면 모두가 볼 수 있게 됩니다.</p>
      {hasQs ? (
        <QuestionFields
          questions={s.wikiApproveQs}
          drafts={s.wikiDrafts}
          onDraft={(qid, text) => op.setWikiDraft(qid, text)}
          placeholder="답변"
          textOf={(q) => String(q?.question ?? "")}
          labelOf={(_q, text) => text}
          hintOf={(q) => String(q?.context ?? "").trim() || undefined}
        />
      ) : (
        <p className="text-(length:--rm-size-control) text-fg-muted">확인 질문 없이 보류 중입니다. 승인하면 같은 요청을 이어합니다.</p>
      )}
      <div>
        <Button
          variant="primary"
          size="sm"
          disabled={s.wikiBusy}
          onClick={() => void op.onWikiApprove()}
        >
          {hasQs ? "답변 보내기" : "승인하고 이어하기"}
        </Button>
      </div>
    </div>
  );
}
