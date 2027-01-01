// 녹음 도크 안의 경고 줄. 마이크 경고·복구 안내·소리 저장 멈춤·연결 끊김은 사라지는 알림 대신
// 도크(상태 줄 바로 위)의 이 줄로 낸다. 첫 문장만 보이고 나머지는 「자세히」 뒤에 둔다(#407, #410).
import { useState } from "react";
import { CircleAlert, CircleCheck, TriangleAlert } from "lucide-react";
import { cn } from "../../lib/cn.ts";
import { splitWarning, type BarMessage } from "./note-view.ts";

const TINT = {
  info: "bg-surface",
  warn: "bg-warn-soft",
  danger: "bg-rec-soft",
} as const;

function MessageIcon({ tone }: { tone: BarMessage["tone"] }) {
  const cls = "mt-[3px] size-4 shrink-0";
  if (tone === "danger") return <CircleAlert aria-hidden className={cn(cls, "text-danger")} />;
  if (tone === "warn") return <TriangleAlert aria-hidden className={cn(cls, "text-warn")} />;
  return <CircleCheck aria-hidden className={cn(cls, "text-brand")} />;
}

/** 경고 줄들. 없으면 아무것도 그리지 않는다. */
export function RecWarnings({ messages }: { messages: BarMessage[] }) {
  if (messages.length === 0) return null;
  return (
    <div data-testid="rec-warnings">
      {messages.map((msg) => <MessageRow key={msg.key} msg={msg} />)}
    </div>
  );
}

/** 경고 한 줄: 첫 문장만 보이고 나머지는 「자세히」 뒤에 둔다(기본 접힘). 어조·아이콘은 그대로. */
function MessageRow({ msg }: { msg: BarMessage }) {
  const [open, setOpen] = useState(false);
  const { head, rest } = splitWarning(msg.text);
  return (
    <div
      role={msg.tone === "danger" ? "alert" : "status"}
      className={cn("mb-1.5 flex items-start gap-2 rounded-md px-3 py-1.5 text-(length:--rm-size-control) leading-relaxed text-fg", TINT[msg.tone])}
    >
      <MessageIcon tone={msg.tone} />
      <p className="min-w-0 flex-1">
        {head}
        {rest && open ? <> {rest}</> : null}
        {rest ? (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
            className="ml-1.5 inline-flex min-h-8 max-sm:min-h-11 max-sm:min-w-11 max-sm:justify-center cursor-pointer items-center rounded-sm px-1.5 text-(length:--rm-size-label) font-medium text-brand underline-offset-2 hover:underline"
          >
            {open ? "접기" : "자세히"}
          </button>
        ) : null}
      </p>
    </div>
  );
}
