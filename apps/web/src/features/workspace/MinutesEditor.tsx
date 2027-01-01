// 회의록 직접 편집 화면: 왼쪽 원문(Markdown), 오른쪽 미리보기. 좁은 화면은 위 도구줄의 원문/미리보기로 전환한다.
// 미리보기 HTML은 본문 표시와 같은 서버 렌더·정제를 거친 것만 넣는다.
import { useEffect } from "react";
import { useStore } from "../../lib/store.ts";
import { cn } from "../../lib/cn.ts";
import { Textarea } from "../../ui/field.tsx";
import { Button } from "../../ui/button.tsx";
import { Callout } from "../../ui/status.tsx";
import { coeditorsLine } from "./coedit-core.ts";
import { editOp, editStore, isStaleRecoveryDraft, setComposing, watchEscapeCancel } from "./edit-store.ts";
import { joinMinutesHeader, splitMinutesHeader } from "./minutes-split.ts";
import { stripHeaderDuplicates } from "./minutes-strip.ts";
import { Ring, useFieldHolders } from "../presence/presence.tsx";
import { optionsStore } from "../note/options.ts";
import { viewOnly } from "../../lib/policy.ts";
import { pastStore } from "../past/past-store.ts";

const INFO_LABELS = { title: "회의명", date: "날짜", timeStart: "시작 시각", timeEnd: "종료 시각",
  venue: "장소", participantsText: "참석자", agenda: "안건", projectValue: "사업 선택", projectEtc: "사업·과제" };

export function MinutesEditor() {
  const e = useStore(editStore());
  const { projectOptions } = useStore(optionsStore);
  const op = editOp();
  const locked = useStore(pastStore, (p) => p.selected?.session_id === e.sid && viewOnly(p.selected));
  const holders = useFieldHolders();
  useEffect(() => watchEscapeCancel(), []);
  const together = e.shared ? coeditorsLine(e.coeditors, null) : "";
  const id = "mtg-edit-source-past";
  // 제목·날짜·일시/장소/참석자는 위 정보 줄에서 고친다. 편집기는 본문만 보이고, 저장할 때 원래 머리글을 되붙인다(서버가 info로 다시 쓴다).
  const { body } = splitMinutesHeader(e.text);
  return (
    <div className="flex flex-col gap-4">
      <p role="status" className="sr-only">회의록 편집기를 열었습니다. 원문 입력창에서 고치세요.</p>
      {together ? <Callout>{together}</Callout> : null}
      {e.msg ? <Callout tone="warn">{e.msg}</Callout> : null}
      {e.archiveReview ? <section aria-label="보관 원문" className="rounded-md border border-line p-4">
        <p>되돌리기 전 보관 원문입니다. 아래 원문은 편집하거나 저장해도 그대로 남습니다.</p>
        <pre data-testid="archive-raw" className="my-3 max-h-72 overflow-auto whitespace-pre-wrap">{e.archiveReview.text}</pre>
        <Button disabled={locked || e.busy || e.resetPending} onClick={() => op.applyArchive()}>현재 회의 정보를 붙여 개인 편집에 적용</Button>
      </section> : null}
      {e.resetPending && !e.busy ? (
        <Callout tone="warn">
          <p>새 원문을 읽은 뒤 편집할 수 있습니다. 다시 열거나 취소해 닫으세요.</p>
          <Button disabled={locked} onClick={() => void op.retryReset(e.generation)}>새 판본 다시 열기</Button>
        </Callout>
      ) : null}
      {e.sharedDrafts.filter((draft) => !isStaleRecoveryDraft(draft.base, e.base)).length ? (
        <Callout tone="warn">
          <p>따로 보관한 초안이 있습니다. 검토를 누르면 새 원문과 비교하며 혼자 편집합니다.</p>
          {e.sharedDrafts.some((draft) => draft.temporary) ? (
            <p>브라우저 보관에 실패한 초안은 이 창에만 남아 있습니다. 창을 닫거나 새로 고치기 전에 검토해 저장하세요.</p>
          ) : null}
          {e.sharedDrafts.filter((draft) => !isStaleRecoveryDraft(draft.base, e.base)).map((draft, index) => (
            <span key={draft.key}>
              <Button disabled={locked || (e.busy && !e.resetPending)} onClick={() => void op.recoverDraft(draft.key)}>
                보관한 v{draft.base} 초안 {index + 1} 검토{draft.temporary ? " (이 창)" : ""}
              </Button>
              <Button variant="ghost" disabled={e.busy && !e.resetPending} onClick={() => op.discardDraft(draft.key)}>
                버리기
              </Button>
            </span>
          ))}
        </Callout>
      ) : null}
      {e.sharedDrafts.filter((draft) => isStaleRecoveryDraft(draft.base, e.base)).length ? (
        <details>
          <summary>오래된 임시본 {e.sharedDrafts.filter((draft) => isStaleRecoveryDraft(draft.base, e.base)).length}개 숨김</summary>
          <p>지금 판{e.base != null ? `v${e.base}` : ""}보다 오래된 임시본입니다. 필요하면 펼쳐서 검토하세요.</p>
          {e.sharedDrafts.filter((draft) => isStaleRecoveryDraft(draft.base, e.base)).map((draft, index) => (
            <span key={draft.key}>
              <Button disabled={locked || (e.busy && !e.resetPending)} onClick={() => void op.recoverDraft(draft.key)}>
                보관한 v{draft.base} 초안 {index + 1} 검토{draft.temporary ? " (이 창)" : ""}
              </Button>
              <Button variant="ghost" disabled={e.busy && !e.resetPending} onClick={() => op.discardDraft(draft.key)}>
                버리기
              </Button>
            </span>
          ))}
        </details>
      ) : null}
      {e.recoveredInfo ? (
        <Callout tone="warn">
          <p>초안에서 고치던 회의 정보입니다. 위 정보 줄은 현재 저장본을 유지합니다.</p>
          <dl className="my-2 whitespace-pre-wrap text-(length:--rm-size-control)">
            {Object.entries(e.recoveredInfo).map(([key, value]) => (
              <div key={key}><dt className="inline font-medium">{INFO_LABELS[key as keyof typeof INFO_LABELS]}: </dt><dd className="inline">{
                key === "projectValue" ? (value === "__etc__" ? "직접 입력" : projectOptions.find((p) => p.id === value)?.label || "(없음)") : value || "(비움)"
              }</dd></div>
            ))}
          </dl>
          <Button disabled={locked || e.busy || e.resetPending || !e.info} onClick={() => op.restoreInfo(e.generation)}>이 정보를 편집에 적용</Button>
        </Callout>
      ) : null}
      {e.rebasedFrom != null ? (
        <details open className="rounded-md border border-line p-4">
          <summary className="cursor-pointer text-(length:--rm-size-control) font-medium">새 기준 판본 v{e.base} 원문 — 아래 초안과 비교하세요</summary>
          <pre className="mt-3 max-h-72 overflow-auto whitespace-pre-wrap text-(length:--rm-size-control)">{e.original}</pre>
        </details>
      ) : null}
      {e.errors.length > 0 ? (
        <Callout tone="warn">
          <p className="font-medium">저장 전에 고칠 곳</p>
          <ul className="mt-1 list-disc pl-5 text-fg-muted">
            {e.errors.map((err) => <li key={err}>{err}</li>)}
          </ul>
        </Callout>
      ) : null}
      <div className="grid gap-8 xl:grid-cols-2">
        <div className={cn("min-w-0", e.pane !== "source" && "max-xl:hidden")}>
          <label htmlFor={id} className="mb-2 block type-label text-fg-muted">원문</label>
          <Ring field="minutes" holders={holders}>
            <Textarea
              id={id}
              value={body}
              spellCheck={false}
              disabled={!locked && (e.busy || e.resetPending)}
              readOnly={locked}
              onChange={(ev) => op.setText(joinMinutesHeader(splitMinutesHeader(e.text).parts, ev.target.value), e.generation)}
              onCompositionStart={() => setComposing(true, e.generation)}
              onCompositionEnd={() => setComposing(false, e.generation)}
              className="min-h-[60vh] p-4 font-mono text-(length:--rm-size-control)"
            />
          </Ring>
        </div>
        <div className={cn("min-w-0", e.pane !== "preview" && "max-xl:hidden")}>
          <p className="mb-2 type-label text-fg-muted">미리보기</p>
          {e.previewHtml ? (
            <div className="minutes-doc mx-auto" dangerouslySetInnerHTML={{ __html: stripHeaderDuplicates(e.previewHtml) }} />
          ) : e.previewError ? (
            <p role="status" className="text-(length:--rm-size-control) text-fg-muted">{e.previewError}</p>
          ) : (
            <p className="text-(length:--rm-size-control) text-fg-faint">미리보기를 만드는 중입니다.</p>
          )}
        </div>
      </div>
    </div>
  );
}
