import { useSend } from "../note/press.ts";
import { pastStore } from "../past/past-store.ts";
import { viewOnly } from "../../lib/policy.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { reviewAnswerEntry, wsOp, wsStore } from "./workspace-store.ts";
import { QuestionFields } from "./QuestionFields.tsx";
import { questionAnswer } from "./question-answer.ts";

export function ConfirmPanel({ forRevision = false }: { forRevision?: boolean }) {
  const s = useStore(wsStore());
  const op = wsOp();
  const selected = useStore(pastStore, (p) => p.selected);
  const send = useSend(s.sid, selected?.session_id === s.sid ? selected?.author_model : undefined);
  const locked = selected?.session_id === s.sid && viewOnly(selected);
  const entry = forRevision ? reviewAnswerEntry(s) : null;
  const version = forRevision ? entry?.version : s.lastFetchStage === "awaiting_answer" ? s.confirmVersion : null;
  if (!version) return null;
  const questions = (entry?.questions ?? s.confirmQuestions).filter((q) => q && String(q?.question ?? "").trim());
  if (questions.length === 0) return null;

  const drafts = forRevision ? s.reviewAnswerDrafts : s.answerDrafts;
  const hasAnswer = questions.some((q) => questionAnswer(q, drafts));
  const sendable = forRevision ? hasAnswer && !s.sendDisabled : hasAnswer || !!s.chatDraft.trim();
  const submit = () => forRevision ? op.submitRevise({ kind: "question_answers" }) : op.submitConfirm();

  return (
    <div className="flex min-w-0 flex-col gap-2">
        <QuestionFields
          questions={questions}
          drafts={drafts}
          disabled={s.dismissBusy || !!s.sending}
          readOnly={locked}
          suggestions
          onDraft={forRevision ? op.setReviewAnswerDraft : op.setAnswerDraft}
          placeholder=""
          textOf={(q) => String(q.question)}
          labelOf={(_q, text) => text}
        />
        <div className="flex gap-2">
          <Button variant="primary" size="sm" disabled={locked || !sendable || s.dismissBusy || !!s.sending} onClick={() => void submit()}>
            {s.sending ? "보내는 중…" : send.label("보내기", { voice: false })}
          </Button>
          <Button variant="ghost" size="sm" disabled={locked || s.dismissBusy || !!s.sending} onClick={() => void op.submitDismiss(forRevision)}>
            {s.dismissBusy ? "취소하는 중…" : forRevision ? "취소" : "질문 닫기"}
          </Button>
        </div>
    </div>
  );
}
