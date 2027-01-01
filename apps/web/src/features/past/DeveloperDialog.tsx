import { useEffect, useRef, useState } from "react";
import { has } from "../../lib/config.ts";
import { errMsg, getJSON, postJSON, q } from "../../lib/api.ts";
import { Button } from "../../ui/button.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { copyToClipboard } from "../access/accounts-api.ts";

type DeveloperInfo = {
  paths: Record<string, string>;
  commands: Record<string, string>;
  chunks_received: number;
  bytes_formatted: string;
  job: { job_id: string; stage: string; error?: string | null; result?: unknown } | null;
};

const PATH_LABELS: Record<string, string> = {
  audio: "음성 파일", effective_audio: "전사에 쓰는 음성", notes: "메모 파일", bundle: "전사 결과 파일",
  canonical_raw: "정본 원문", canonical_wiki: "정본 위키",
};
const COMMAND_LABELS: Record<string, string> = { transcribe: "전사 명령", transcribe_dry_run: "연습 전사 명령" };
const label = "text-(length:--rm-size-label) text-fg-muted";
const code = "max-h-40 overflow-auto rounded-md bg-canvas p-2 font-mono text-(length:--rm-size-label) whitespace-pre-wrap break-all";

function useDeveloperInfo(sid: string, everyMs: number) {
  const [state, setState] = useState<{ info: DeveloperInfo | null; error: string }>({ info: null, error: "" });
  useEffect(() => {
    const stop = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      try {
        const info = await getJSON<DeveloperInfo>(`/api/meetings/developer?${q({ session_id: sid })}`, stop.signal);
        if (stop.signal.aborted) return;
        setState({ info, error: "" });
      } catch (err) {
        if (stop.signal.aborted) return;
        setState((old) => ({ info: old.info, error: errMsg(err) }));
      }
      timer = setTimeout(load, everyMs);
    };
    void load();
    return () => { stop.abort(); clearTimeout(timer); };
  }, [sid, everyMs]);
  return state;
}

const canPracticeRun = has("practice-run");
const countsText = (info: DeveloperInfo) => `조각 ${info.chunks_received}개 · ${info.bytes_formatted}`;

export function DeveloperCounts({ sid }: { sid: string }) {
  const { info } = useDeveloperInfo(sid, 5000);
  return info ? <p className={`pb-1 text-center tabular-nums ${label}`}>{countsText(info)}</p> : null;
}

function CopyRow({ name, value }: { name: string; value: string }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center justify-between gap-2">
        <span className={label}>{name}</span>
        <Button variant="ghost" aria-label={`${name} 복사`} onClick={() => void copyToClipboard(value).then(setCopied)}>
          {copied === null ? "복사" : copied ? "복사됨" : "복사 못 함"}
        </Button>
      </div>
      <pre className={code}>{value}</pre>
    </div>
  );
}

export function DeveloperDialog({ sid, onClose }: { sid: string; onClose: () => void }) {
  const { info, error } = useDeveloperInfo(sid, 2000);
  const [dryRun, setDryRun] = useState<{ busy: boolean; error: string }>({ busy: false, error: "" });
  const closed = useRef<AbortSignal>(null);
  useEffect(() => {
    const stop = new AbortController();
    closed.current = stop.signal;
    return () => stop.abort();
  }, []);
  const startDryRun = async () => {
    const signal = closed.current;
    setDryRun({ busy: true, error: "" });
    try {
      await postJSON("/api/meetings/transcribe", { session_id: sid, dry_run: true });
      if (signal?.aborted) return;
      setDryRun({ busy: false, error: "" });
    } catch (err) {
      if (signal?.aborted) return;
      setDryRun({ busy: false, error: errMsg(err) });
    }
  };
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }} title="개발자 정보" wide>
      <div className="flex flex-col gap-3">
        {error ? <p role="alert" className="text-(length:--rm-size-control) text-danger">{error}</p> : null}
        {info ? (
          <>
            <p className="text-(length:--rm-size-control) tabular-nums">{countsText(info)}</p>
            {Object.entries(info.paths).map(([key, value]) => value ? <CopyRow key={key} name={PATH_LABELS[key] ?? key} value={value} /> : null)}
            {Object.entries(info.commands).map(([key, value]) => <CopyRow key={key} name={COMMAND_LABELS[key] ?? key} value={value} />)}
            {info.job ? (
              <details>
                <summary className={`cursor-pointer ${label}`}>{`최근 작업 결과 (${info.job.stage})`}</summary>
                <pre className={code}>{JSON.stringify(info.job, null, 2)}</pre>
              </details>
            ) : null}
            {canPracticeRun ? (
              <div className="flex flex-col items-start gap-1">
                <Button variant="secondary" disabled={dryRun.busy} onClick={() => void startDryRun()}>연습 전사 (모델 호출 없음)</Button>
                {dryRun.error ? <p role="alert" className="text-(length:--rm-size-control) text-danger">{dryRun.error}</p> : null}
              </div>
            ) : null}
          </>
        ) : error ? null : <p className={label}>불러오는 중입니다…</p>}
      </div>
    </Dialog>
  );
}
