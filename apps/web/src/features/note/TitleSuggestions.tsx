import { useLayoutEffect, useState } from "react";
import { Sparkles } from "lucide-react";
import { Button } from "../../ui/button.tsx";
import { Popover, PopoverContent, PopoverTrigger } from "../../ui/overlay.tsx";
import { NoticeRetry } from "../../ui/status.tsx";
import {
  loadPrepSessions, prepRecommendationsFailure, titleRecommendations, type TitleSuggestion,
} from "./prep-recommendations.ts";
import { usePrepCheck } from "./use-prep-check.ts";

type Request = { kind: "loading" } | { kind: "failed"; error: string } | { kind: "ready"; value: TitleSuggestion[] };

export function TitleSuggestions({ title, disabled, onApply }: {
  title: string; disabled: boolean; onApply: (title: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [request, setRequest] = useState<Request>({ kind: "loading" });
  const check = usePrepCheck(title, !open || disabled);

  useLayoutEffect(() => {
    setRequest({ kind: "loading" });
    if (!open || check.signedOut) return;
    const controller = new AbortController();
    let active = true;
    const timeout = window.setTimeout(() => controller.abort(), 10_000);
    void loadPrepSessions(controller.signal).then(
      sessions => { if (active) setRequest({ kind: "ready", value: titleRecommendations(sessions, title) }); },
      err => { if (active) setRequest({ kind: "failed", error: prepRecommendationsFailure(err) }); },
    ).finally(() => window.clearTimeout(timeout));
    return () => {
      active = false;
      controller.abort();
      window.clearTimeout(timeout);
    };
  }, [open, title, attempt, check.revision, check.signedOut]);

  function retry() {
    check.clearError();
    setAttempt(current => current + 1);
  }

  return (
    <Popover open={open && !check.signedOut} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button type="button" size="sm" variant="ghost" disabled={disabled} aria-label="제목 추천" title="제목 추천">
          <Sparkles aria-hidden="true" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" aria-label="제목 추천">
        <h3 className="mb-2 text-(length:--rm-size-control) font-semibold">최근 회의 제목</h3>
        {request.kind === "loading" ? <p role="status" className="text-(length:--rm-size-label) text-fg-muted">제목 추천을 불러오는 중입니다.</p>
          : request.kind === "failed" ? (
            <p role="alert" className="text-(length:--rm-size-label) text-fg-muted">
              {request.error} <NoticeRetry onRetry={retry}>다시 불러오기</NoticeRetry>
            </p>
          ) : !request.value.length ? (
            <p className="text-(length:--rm-size-label) text-fg-muted">추천할 제목이 없습니다. 회의명을 직접 입력해 주세요.</p>
          ) : (
            <div className="grid gap-1">
              {request.value.map(({ title: suggestion, count, lastDate }) => (
                <Button key={suggestion} variant="ghost" size="md" disabled={disabled || check.checking}
                  className="h-auto min-h-11 w-full justify-start whitespace-normal px-2 py-1.5 text-start font-normal"
                  onClick={() => void check.verifyAndApply(
                    async signal => titleRecommendations(await loadPrepSessions(signal), title).some(row => row.title === suggestion),
                    () => { onApply(suggestion); setOpen(false); },
                  )}>
                  <span className="min-w-0 flex-1 break-words">{suggestion}</span>
                  <small className="shrink-0 text-fg-muted">{count}회{lastDate ? ` · ${lastDate}` : ""}</small>
                </Button>
              ))}
              {check.checking ? <p role="status">추천을 확인하고 있습니다.</p> : null}
              {check.error ? <p role="alert">{check.error} <NoticeRetry onRetry={retry}>다시 불러오기</NoticeRetry></p> : null}
            </div>
          )}
      </PopoverContent>
    </Popover>
  );
}
