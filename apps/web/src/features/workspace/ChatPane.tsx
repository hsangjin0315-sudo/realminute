// 오른쪽 조수 패널(대화). 옛 화면의 renderMessages·renderOneMessage·isNearBottom,
// onChatSend·onWorkspaceCancel·refreshInputMode를 옮겼다.
import { pastStore } from "../past/past-store.ts";
import { useSend } from "../note/press.ts";
import { useEffect, useRef, useState } from "react";
import {
  ChatComposer,
  ChatMessage as AstryxMessage,
  ChatMessageBubble as AstryxBubble,
  ChatMessageMetadata as AstryxMeta,
  ChatSendButton,
  ChatSystemMessage as AstryxSystem,
  useChatComposerContext,
} from "@astryxdesign/core/Chat";
import { InternationalizationProvider } from "@astryxdesign/core/i18n";
import koKR from "@astryxdesign/core/locales/ko-KR.generated.js";
import { useStore } from "../../lib/store.ts";
import { findVersion, fmtClock, fmtVersion } from "../../lib/format.ts";
import { cn } from "../../lib/cn.ts";
import { viewOnly } from "../../lib/policy.ts";
import { cleanNoticeText, cleanUserError } from "../../lib/user-copy.ts";
import { failureText } from "../../lib/fail-cause.ts";
import { Button } from "../../ui/button.tsx";
import { NoticeRetry, PaneState } from "../../ui/status.tsx";
import { Textarea } from "../../ui/field.tsx";
import type { ChatMessage, Question } from "../../types.ts";
import { FALLBACK_QUESTION_TEXT, REVISION_INPUT_HINT, roleName, wsOp, wsStore, answerEntryOf, reviewAnswerEntry } from "./workspace-store.ts";
import { ConfirmPanel } from "./ConfirmPanel.tsx";
import { QuestionFields } from "./QuestionFields.tsx";
import { questionAnswer } from "./question-answer.ts";
import { isChatVisibleMessage, useWorking } from "./WorkProgress.tsx";
import { setTab } from "./review-ui.ts";

export function ChatPane({ className }: { className?: string }) {
  const s = useStore(wsStore());
  const op = wsOp();
  const { working } = useWorking();
  const logRef = useRef<HTMLDivElement>(null);
  const revision = reviewAnswerEntry(s);
  const selected = useStore(pastStore, (p) => p.selected);
  const send = useSend(s.sid, selected?.session_id === s.sid ? selected?.author_model : undefined);
  const sendMark = send.label("보내기", { voice: false });
  const locked = selected?.session_id === s.sid && viewOnly(selected);

  // 새 내용이 오면 맨 아래 근처에 있을 때만 따라내린다(옛 화면의 renderMessages).
  useEffect(() => {
    const log = logRef.current;
    if (log && s.chatAutoScroll) {
      log.scrollTop = log.scrollHeight;
      if (s.jumpVisible) op.jumpToBottom();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [s.chatMessages, s.echo, working, revision?.version]);

  const answerEntry = answerEntryOf(s.chatMessages, s.lastFetchStage, s.confirmVersion, s.confirmQuestions);
  const confirmVisible = answerEntry === "confirm";
  const showAnswerForm = answerEntry !== null || revision !== null;
  const revisionHint = s.chatHint === REVISION_INPUT_HINT && !failureText(s.recovery);
  const ComposerSection = showAnswerForm ? "details" : "div";
  const latestQuestion = s.chatMessages.findLast((m) => m?.kind === "question");
  const replacedQuestion = revision && latestQuestion?.questions?.length === revision.questions.length &&
    revision.questions.every((q, i) => q.id === latestQuestion.questions?.[i]?.id && q.question === latestQuestion.questions?.[i]?.question)
    ? latestQuestion.id : null;
  const visibleMessages = s.chatMessages.filter((m) => isChatVisibleMessage(m) && m.id !== replacedQuestion);
  const hasDoc = !!s.docHtml || !!s.docRaw;

  return (
    <InternationalizationProvider locale="ko-KR" messages={{ "ko-KR": koKR }}>
    <aside
      className={cn("flex min-h-0 flex-1 flex-col border-line bg-surface", className)}
    >
      {/* 일하는 중의 진행 상황과 작업 취소는 회의록 칸 한 곳에만 둔다. 답변을 기다릴 때만 여기서 취소한다. */}
      <div className={cn("flex h-12 shrink-0 items-center justify-between border-b border-line px-4", !(s.cancelVisible && !working) && "lg:hidden")}>
        <h2 className="text-(length:--rm-size-control) font-medium lg:sr-only">대화</h2>
        {s.cancelVisible && !working ? (
          <Button variant="danger" size="sm" className="max-sm:min-h-11 pointer-coarse:min-h-11" disabled={s.cancelBusy} onClick={() => void op.onWorkspaceCancel()}>
            {s.cancelBusy ? "취소하는 중…" : "작업 취소"}
          </Button>
        ) : null}
      </div>
      <div
        ref={logRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          op.setAutoScroll(el.scrollHeight - el.scrollTop - el.clientHeight < 80);
        }}
        className="astryx-workspace relative min-h-0 flex-1 overflow-y-auto px-4 py-4"
        aria-live="polite"
      >
        <ol className="flex flex-col gap-5">
          {confirmVisible ? (
            <li><ConfirmPanel /></li>
          ) : null}
          {s.chatError ? (
            <li>
              <PaneState kind="error" className="px-0" onRetry={() => void op.refreshChat()}>{`대화를 불러오지 못했습니다: ${cleanUserError(s.chatError)}`}</PaneState>
            </li>
          ) : null}
          {visibleMessages.map((m) => (
            <ChatItem key={m.id} msg={m} answerable={answerEntry === "inline" && m.id === latestQuestion?.id} />
          ))}
          {revision ? <li><ConfirmPanel forRevision /></li> : null}
          {s.echo ? (
            <li className="opacity-70">
              <AstryxMessage sender="user">
                <AstryxBubble
                  name="나"
                  metadata={
                    <AstryxMeta status={s.sending ? "sending" : "sent"} />
                  }>
                  {s.echo.text}
                </AstryxBubble>
              </AstryxMessage>
            </li>
          ) : null}
        </ol>
        {s.jumpVisible ? (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => {
              const log = logRef.current;
              if (log) log.scrollTop = log.scrollHeight;
              op.jumpToBottom();
            }}
            className="absolute bottom-3 left-1/2 -translate-x-1/2"
          >
            새 메시지 ↓
          </Button>
        ) : null}
      </div>
      {working && !hasDoc ? (
        <p className="shrink-0 border-t border-line px-4 py-2 text-(length:--rm-size-label) text-fg-muted lg:hidden">
          <Button variant="link" size="sm" className="pointer-coarse:min-h-11" onClick={() => {
            setTab("doc");
            requestAnimationFrame(() => document.getElementById("mtg-body-progress")?.scrollIntoView({ block: "start" }));
          }}>진행 상황 보기</Button>
        </p>
      ) : null}
      {showAnswerForm && (s.inputModeError || /보내지 못했습니다|보낼 수 없습니다|4,000자|닫지 못했습니다/.test(s.chatHint)) ? (
        <div className="flex items-center gap-2 px-3 text-(length:--rm-size-label) text-fg-muted">
          <p role="status">{s.chatHint}</p>
          {s.inputModeError ? <NoticeRetry onRetry={() => void op.refreshInputMode()}>상태 다시 확인</NoticeRetry> : null}
        </div>
      ) : null}
      <ComposerSection className="astryx-workspace shrink-0 border-t border-line bg-surface p-3">
        {showAnswerForm ? (
          <summary className="cursor-pointer text-(length:--rm-size-label) text-fg-muted">{revision ? "수정 요청" : "덧붙임"}</summary>
        ) : null}
        {s.chatSettled ? (
          <div className="flex items-center gap-2">
            <p role="status" className="min-w-0 flex-1 text-(length:--rm-size-label) leading-snug text-fg-muted">{s.chatHint}</p>
            {s.chatError ? <button type="button" className="text-(length:--rm-size-label) underline" onClick={() => void op.refreshChat()}>다시 불러오기</button> : null}
            {s.inputModeError ? <button type="button" className="text-(length:--rm-size-label) underline" onClick={() => void op.refreshInputMode()}>상태 다시 확인</button> : null}
          </div>
        ) : (
        <ChatComposer
          value={s.chatDraft}
          onChange={(v) => op.setChatDraft(v)}
          onSubmit={() => { if (!locked) op.onChatSend(); }}
          placeholder="수정 요청이나 답변을 입력…"
          isDisabled={s.chatDisabled || !!s.sending}
          className="rm-chat-composer"
          input={<ComposerInput readOnly={locked} showSend={answerEntry === null && !locked} revisionHint={revisionHint} />}
          sendButton={<span data-unused-chat-footer hidden />}
        />
        )}
        {!s.chatSettled && sendMark !== "보내기" ? <p className="mt-1 text-right text-(length:--rm-size-label) text-fg-muted">{sendMark}</p> : null}
        {!s.chatSettled && !showAnswerForm && !revisionHint && s.chatHint ? (
          <div className="mt-2 flex items-center gap-2">
            <p role="status" className="min-w-0 flex-1 text-(length:--rm-size-label) leading-snug text-fg-muted">{s.chatHint}</p>
            {s.inputModeError ? <NoticeRetry onRetry={() => void op.refreshInputMode()}>상태 다시 확인</NoticeRetry> : null}
          </div>
        ) : null}
      </ComposerSection>
    </aside>
    </InternationalizationProvider>
  );
}

function ComposerInput({ readOnly, showSend, revisionHint }: { readOnly: boolean; showSend: boolean; revisionHint: boolean }) {
  const ctx = useChatComposerContext();
  const op = wsOp();
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (!ctx?.inputControlRef) return;
    ctx.inputControlRef.current = { focus: () => ref.current?.focus() };
    return () => {
      if (ctx?.inputControlRef) ctx.inputControlRef.current = null;
    };
  }, [ctx]);
  if (!ctx) return null;
  return (
    <div className="flex min-w-0 items-center gap-2">
      <label htmlFor="ws-chat-input-past" className="sr-only">수정 요청이나 답변 입력</label>
      {revisionHint ? <span id="ws-chat-input-hint" className="sr-only">{REVISION_INPUT_HINT}</span> : null}
      <Textarea
        ref={ref}
        id="ws-chat-input-past"
        aria-describedby={revisionHint ? "ws-chat-input-hint" : undefined}
        rows={2}
        quiet
        value={ctx.value}
        placeholder={ctx.placeholder}
        disabled={ctx.isDisabled}
        readOnly={readOnly}
        className="max-h-40"
        onChange={(e) => ctx.onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing) return;
          if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
            e.preventDefault();
            if (!readOnly) op.onChatSend();
          }
        }}
      />
      {showSend ? <ChatSendButton className="shrink-0 pointer-coarse:min-h-11 pointer-coarse:min-w-11" /> : null}
    </div>
  );
}

function ChatItem({ msg, answerable }: { msg: ChatMessage; answerable?: boolean }) {
  const kind = msg?.kind ?? "stage";
  const role = msg?.role ?? "system";

  if (role !== "agent" && role !== "user") {
    return (
      <li>
        <AstryxSystem variant="divider">{msg.text} · {fmtClock(msg.ts)}</AstryxSystem>
      </li>
    );
  }

  if (role === "user") {
    return (
      <li>
        <AstryxMessage sender="user">
          <AstryxBubble
            metadata={
              <AstryxMeta timestamp={<span>{fmtClock(msg.ts)}</span>} status="read" />
            }>
            {msg.text}
          </AstryxBubble>
        </AstryxMessage>
      </li>
    );
  }

  const bodyText = msg?.text ?? "";
  const question = kind === "question";
  const emptyReport = (kind === "report" || kind === "revision") && !bodyText.trim();
  const name = (
    <span className="inline-flex items-center gap-2">
      <span className="font-medium">{roleName(role)}</span>
      {msg.version ? <VersionBadge version={msg.version} kind={kind} /> : null}
    </span>
  );
  const stamp = <span>{fmtClock(msg.ts)}</span>;
  if (question && answerable) {
    return (
      <li>
        <QuestionForm msg={msg} />
      </li>
    );
  }
  return (
    <li>
      <AstryxMessage sender="assistant">
        <AstryxBubble
          width={question ? "100%" : undefined}
          name={name}
          metadata={<AstryxMeta timestamp={stamp} />}>
          {emptyReport ? (
            <span>{msg.version ? `새 판본 v${msg.version}을 만들었습니다` : "새 판본을 만들었습니다"}</span>
          ) : question ? (
            <QuestionHistory msg={msg} />
          ) : (
            <AgentBody text={bodyText} />
          )}
        </AstryxBubble>
      </AstryxMessage>
    </li>
  );
}

function QuestionHistory({ msg }: { msg: ChatMessage }) {
  const questions = Array.isArray(msg.questions) ? msg.questions : [];
  const lines = questions.flatMap((q, index) => {
    const text = typeof q?.question === "string" ? q.question.trim() : "";
    return text ? [{ text, key: `${q.id}-${index}` }] : [];
  });
  return lines.length ? (
    <ol className="list-decimal space-y-1 pl-5 break-keep wrap-anywhere whitespace-pre-wrap">
      {lines.map(({ key, text }) => <li key={key}>{text}</li>)}
    </ol>
  ) : (
    <p className="break-keep wrap-anywhere whitespace-pre-wrap">{msg.text}</p>
  );
}

function VersionBadge({ version, kind }: { version: number; kind: string }) {
  const s = useStore(wsStore());
  let title: string | undefined;
  if (kind === "report" || kind === "revision") {
    const rec = findVersion(s.versionIndex, version);
    const ts = rec?.created_at ? fmtVersion(rec.created_at, true) : "";
    if (ts) title = `${ts} 생성`;
  }
  return (
    <span title={title} className="rounded-sm border border-line px-1 font-mono text-(length:--rm-size-small) text-fg-muted">
      v{version}
    </span>
  );
}

function AgentBody({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const clean = cleanNoticeText(text);
  const long = clean.split("\n").length > 8;
  return (
    <div>
      <p className={cn("min-w-0 break-words [overflow-wrap:anywhere] text-(length:--rm-size-control) leading-relaxed whitespace-pre-wrap text-fg", long && !open && "line-clamp-8")}>
        {clean}
      </p>
      {long ? (
        <Button variant="link" size="sm" onClick={() => setOpen((v) => !v)}>
          {open ? "접기" : "전체 보기"}
        </Button>
      ) : null}
    </div>
  );
}

function QuestionForm({ msg }: { msg: ChatMessage }) {
  const s = useStore(wsStore());
  const selected = useStore(pastStore, (p) => p.selected);
  const send = useSend(s.sid, selected?.session_id === s.sid ? selected?.author_model : undefined);
  const op = wsOp();
  const locked = selected?.session_id === s.sid && viewOnly(selected);
  const questions: Question[] = Array.isArray(msg.questions) && msg.questions.length > 0
    ? msg.questions
    : (msg.question_ids ?? []).map((id) => ({ id, question: FALLBACK_QUESTION_TEXT }));
  const answers = questions.map((q) => ({ id: String(q?.id ?? ""), answer: questionAnswer(q, s.answerDrafts) }));
  const allBlank = answers.every((item) => !item.answer);
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <QuestionFields
        questions={questions}
        drafts={s.answerDrafts}
        disabled={!!s.sending}
        readOnly={locked}
        suggestions
        onDraft={(qid, text) => op.setAnswerDraft(qid, text)}
        placeholder=""
        textOf={(q) => String(q?.question ?? "확인해주세요")}
        labelOf={(_q, text) => text}
      />
      {s.emptyAnswerArmed && allBlank && !s.sending ? (
        <p role="status" className="text-(length:--rm-size-label) leading-snug text-fg-muted">답하지 않고 미확인으로 진행할까요? 그대로 다시 누르면 빈 항목은 미확인으로 처리됩니다.</p>
      ) : null}
      <div>
        <Button variant="primary" size="sm" disabled={locked || !!s.sending} onClick={() => void op.submitAnswer(msg.job_id ?? null, answers)}>
          {s.sending === "answer" ? "보내는 중…" : send.label(allBlank ? "미확인으로 진행" : "보내기", { voice: false })}
        </Button>
      </div>
    </div>
  );
}
