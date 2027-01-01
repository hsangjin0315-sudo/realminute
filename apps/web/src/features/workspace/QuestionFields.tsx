import type { ChangeEvent, ReactNode } from "react";
import { Field, Input, Textarea } from "../../ui/field.tsx";
import type { Question } from "../../types.ts";
import { suggestedAnswer } from "./question-answer.ts";

export function QuestionFields({ questions, drafts, onDraft, placeholder, textOf, labelOf, hintOf, disabled, readOnly, suggestions }: {
  questions: Question[];
  drafts: Record<string, string>;
  disabled?: boolean;
  readOnly?: boolean;
  suggestions?: boolean;
  onDraft: (qid: string, text: string) => void;
  placeholder: string;
  textOf: (q: Question) => string;
  labelOf: (q: Question, text: string) => ReactNode;
  hintOf?: (q: Question) => string | undefined;
}) {
  return (
    <>
      {questions.map((q) => {
        const qid = String(q?.id ?? "");
        const text = textOf(q);
        const suggestion = suggestions ? suggestedAnswer(q) : "";
        const options = suggestions && Array.isArray(q?.options)
          ? q.options.filter((option) => typeof option === "string" && option.trim()) : [];
        const question = options.length ? `${text} (${options.join(" · ")})` : text;
        const input = {
          value: drafts[qid] ?? "",
          maxLength: 4000,
          placeholder: suggestion || placeholder,
          "aria-label": question,
          disabled,
          readOnly,
          onChange: (event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => onDraft(qid, event.target.value),
        };
        return (
          <Field key={qid || text} label={labelOf(q, question)} hint={hintOf?.(q)} className={suggestions ? "gap-1" : undefined}>
            {suggestions ? (
              <div className="grid min-w-0 grid-cols-[minmax(0,1fr)]">
                <span aria-hidden className="invisible col-start-1 row-start-1 border border-transparent px-2.5 py-1.5 text-(length:--rm-size-control) leading-relaxed wrap-anywhere whitespace-pre-wrap">
                  {input.value || suggestion}
                </span>
                <Textarea {...input} rows={1} className="col-start-1 row-start-1 h-full min-h-8 resize-none wrap-anywhere focus:placeholder:text-transparent max-sm:min-h-11" />
              </div>
            ) : <Input {...input} />}
          </Field>
        );
      })}
    </>
  );
}
