import { useEffect, useRef, useState } from "react";
import { Button } from "../../ui/button.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { PaneState } from "../../ui/status.tsx";
import {
  createDialogBusyGate,
  formatAccessError,
  loadShared,
  loadSharedMinutes,
  shareDay,
  type SharedRow,
} from "./access-store.ts";

export function SharedMinutesDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [rows, setRows] = useState<SharedRow[] | null>(null);
  const [doc, setDoc] = useState<{ title: string; until: string; html: string } | null>(null);
  const [error, setError] = useState("");
  const gate = useRef(createDialogBusyGate());

  const run = async <T,>(load: () => Promise<T>, show: (value: T) => void) => {
    const seq = gate.current.startLoad();
    setError("");
    try {
      const value = await load();
      if (gate.current.isLoadCurrent(seq)) show(value);
    } catch (err) {
      if (gate.current.isLoadCurrent(seq)) setError(formatAccessError(err, "공유받은 회의록을 불러오지 못했습니다."));
    }
  };

  const reloadList = () => {
    setDoc(null);
    setRows(null);
    void run(loadShared, setRows);
  };

  useEffect(() => {
    if (!open) return;
    reloadList();
    return () => gate.current.reset();
  }, [open]);

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      wide
      title={doc ? doc.title || "제목 없는 회의" : "공유받은 회의록"}
      description={doc ? `${shareDay(doc.until)}까지 볼 수 있습니다.` : "다른 사람이 기한을 두고 보여 준 회의록입니다."}
      footer={<>
        {doc || error ? <Button variant="secondary" size="sm" onClick={reloadList}>목록으로</Button> : null}
        <Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>닫기</Button>
      </>}
    >
      {error ? (
        <PaneState kind="error" onRetry={reloadList}>{error}</PaneState>
      ) : doc ? (
        <div className="minutes-doc mx-auto" dangerouslySetInnerHTML={{ __html: doc.html }} />
      ) : rows === null ? (
        <PaneState kind="loading">불러오는 중입니다.</PaneState>
      ) : rows.length === 0 ? (
        <PaneState kind="empty">공유받은 회의록이 없습니다. 누군가 회의록을 공유하면 여기에 보입니다.</PaneState>
      ) : (
        <ul className="flex flex-col divide-y divide-line rounded-md border border-line bg-surface">
          {rows.map((row) => (
            <li key={row.ref}>
              <button
                type="button"
                className="flex min-h-11 w-full cursor-pointer flex-col gap-0.5 px-3 py-2 text-left hover:bg-hover"
                onClick={() => void run(() => loadSharedMinutes(row.ref), setDoc)}
              >
                <span className="text-(length:--rm-size-control) font-medium wrap-anywhere">{row.title || "제목 없는 회의"}</span>
                <span className="text-(length:--rm-size-label) text-fg-muted">{`${shareDay(row.until)}까지`}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </Dialog>
  );
}
