import { pastStore } from "./past-store.ts";
import { useSend } from "../note/press.ts";
import { useState } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { retryDetail } from "./past-store.ts";
import { clockText, closeTrim, saveTrim, trimStore } from "./trim-store.ts";
import type { TrimSuggestion } from "../../types.ts";

const note = "text-(length:--rm-size-control) text-fg-muted";

function TrimForm({ suggestion, saving, error }: { suggestion: TrimSuggestion; saving: boolean; error: string }) {
  const [text, setText] = useState(() => suggestion.suggested_end_sec === null ? "" : clockText(suggestion.suggested_end_sec));
  return (
    <form className="flex flex-col gap-3" onSubmit={(event) => { event.preventDefault(); void saveTrim(text); }}>
      <p className={note}>{suggestion.message}</p>
      <label className="flex flex-col gap-1 text-(length:--rm-size-control) text-fg">
        {`여기까지 남기기 (분:초, 전체 ${clockText(suggestion.duration_sec)})`}
        <Input inputMode="numeric" autoComplete="off" placeholder="42:30" value={text} disabled={saving} onChange={(event) => setText(event.target.value)} />
      </label>
      {error ? <p role="alert" className="text-(length:--rm-size-control) text-danger">{error}</p> : null}
      <div className="flex justify-end gap-2">
        <Button variant="secondary" type="button" onClick={closeTrim}>취소</Button>
        <Button variant="primary" type="submit" disabled={saving || !text.trim()}>{saving ? "자르는 중…" : "자르기"}</Button>
      </div>
    </form>
  );
}

export function TrimDialog({ sid }: { sid: string }) {
  const trim = useStore(trimStore);
  const selected = useStore(pastStore, (p) => p.selected);
  const send = useSend(trim.sid, selected?.session_id === trim.sid ? selected?.author_model : undefined);
  const { phase } = trim;
  return (
    <Dialog
      open={trim.sid === sid}
      onOpenChange={(open) => { if (!open) closeTrim(); }}
      title="녹음 끝부분 자르기"
      description="원본은 그대로 남습니다. 자른 뒤 녹취록을 다시 전사해야 반영됩니다."
    >
      <div aria-live="polite">
        {phase.kind === "loading" ? <p className={note}>녹음 끝의 조용한 구간을 찾는 중입니다…</p> : null}
        {phase.kind === "error" ? <p role="alert" className="text-(length:--rm-size-control) text-danger">{phase.message}</p> : null}
        {phase.kind === "done" ? (
          <div className="flex flex-col gap-3">
            <p className={note}>{`${phase.trim.end_formatted}까지 남겼습니다. 원본 길이는 ${phase.trim.original_duration_formatted}입니다.`}</p>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={closeTrim}>닫기</Button>
              <Button variant="primary" onClick={() => { closeTrim(); void retryDetail({ operation: "transcript_only" }); }}>{send.label("녹취록 다시 전사", { write: false })}</Button>
            </div>
          </div>
        ) : null}
      </div>
      {phase.kind === "ready" || phase.kind === "saving" ? (
        <TrimForm suggestion={phase.suggestion} saving={phase.kind === "saving"} error={phase.kind === "ready" ? phase.error : ""} />
      ) : null}
    </Dialog>
  );
}
