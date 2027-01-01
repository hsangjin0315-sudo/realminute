import { useEffect, useState } from "react";
import { CalendarDays, FileAudio, X } from "lucide-react";
import { useStore } from "../../lib/store.ts";
import { fmtBytes, fmtKoDuration } from "../../lib/format.ts";
import { Input, PropRow } from "../../ui/field.tsx";
import { Button } from "../../ui/button.tsx";
import { flowStore } from "./flow-store.ts";
import { onFileChosen } from "./flow.ts";

/** The preview URL belongs to this selection, independently of the durable upload job. */
export function SelectedAudio() {
  const f = useStore(flowStore);
  const file = f.selectedFile;
  const [preview, setPreview] = useState<{ file: File; url: string } | null>(null);
  const [duration, setDuration] = useState<{ file: File; seconds: number | null } | null>(null);
  useEffect(() => {
    if (!file) { setPreview(null); return; }
    const url = URL.createObjectURL(file);
    setPreview({ file, url });
    return () => URL.revokeObjectURL(url);
  }, [file]);
  if (!file) return null;
  const busy = f.uploadDisabled || f.isRecording;
  return <section aria-label="선택한 녹음 파일" className="mb-2 border-b border-line pb-3">
    <div className="flex min-w-0 items-start gap-3">
      <FileAudio aria-hidden className="mt-1 size-4 shrink-0 text-fg-faint" />
      <div className="min-w-0 flex-1">
        <h2 className="break-words text-(length:--rm-size-control) font-medium">{file.name}</h2>
        <p className="mt-1 text-(length:--rm-size-label) text-fg-muted tabular-nums">
          {fmtBytes(file.size)} · {duration?.file === file ? duration.seconds == null ? "길이 확인 불가" : fmtKoDuration(duration.seconds) : "길이 확인 중"}
        </p>
      </div>
      <Button variant="ghost" size="iconSm" disabled={busy} aria-label="녹음 파일 선택 해제" onClick={() => onFileChosen(null)}><X /></Button>
    </div>
    {preview?.file === file ? <audio
      controls preload="metadata" src={preview.url} aria-label="선택한 녹음 미리 듣기" className="mt-3 h-9 w-full"
      onLoadedMetadata={(e) => setDuration({ file, seconds: Number.isFinite(e.currentTarget.duration) ? e.currentTarget.duration : null })}
      onError={() => setDuration({ file, seconds: null })}
    /> : null}
    <div className="mt-3"><PropRow icon={<CalendarDays />} label="회의 날짜" htmlFor="mtg-upload-date" hint={f.uploadDateLocked ? "확정됨" : undefined}>
      <Input quiet id="mtg-upload-date" type="date" required disabled={busy || f.uploadDateLocked} value={f.uploadDate}
        onChange={(e) => flowStore.set({ uploadDate: e.target.value })} />
    </PropRow></div>
  </section>;
}
