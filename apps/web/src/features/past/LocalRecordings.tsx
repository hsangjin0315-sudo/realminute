import { Badge } from "../../ui/status.tsx";
import { Button } from "../../ui/button.tsx";
import { cn } from "../../lib/cn.ts";
import { localRecordingActions, localRecordingText, type LocalRecordingRow } from "./local-recordings.ts";

export function LocalRecordings({ rows, onRetry, onDelete, onOpenMinutes, className }: {
  rows: LocalRecordingRow[];
  onRetry: (key: string) => void;
  onDelete: (key: string) => void;
  onOpenMinutes: (sid: string) => void;
  className?: string;
}) {
  return (
    <section aria-label="이 기기에 남은 녹음" className={cn("border-b border-line px-3 py-2", className)}>
      <p className="text-(length:--rm-size-label) font-medium text-fg">이 기기에 남은 녹음</p>
      {rows.length === 0 ? (
        <p className="text-(length:--rm-size-label) text-fg-muted">이 기기에 남은 녹음이 없습니다.</p>
      ) : (
        <ul className="mt-1 flex flex-col gap-1.5">
          {rows.map((row) => {
            const copy = localRecordingText(row);
            const actions = localRecordingActions(row);
            return (
              <li key={row.key} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-line bg-raised px-2 py-1.5">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <Badge tone={copy.tone}>{copy.label}</Badge>
                    <span className="text-(length:--rm-size-label) text-fg-muted">{row.date || "날짜 미확인"}</span>
                  </div>
                  <p className="text-(length:--rm-size-label) text-fg">{copy.detail}</p>
                </div>
                <div className="flex items-center gap-1">
                  {actions.retry ? (
                    <Button variant="ghost" size="sm" data-retry={row.key} onClick={() => onRetry(row.key)}>다시 보내기</Button>
                  ) : null}
                  {actions.openSid ? (
                    <Button variant="link" size="sm" data-open-sid={actions.openSid}
                      onClick={() => onOpenMinutes(actions.openSid as string)}>회의록 열기</Button>
                  ) : null}
                  {actions.remove ? (
                    <Button variant="ghost" size="sm" data-delete={row.key} onClick={() => onDelete(row.key)}>삭제</Button>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
