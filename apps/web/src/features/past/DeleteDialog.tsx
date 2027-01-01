// 삭제 확인 대화상자. 옛 화면 §8 대화상자(render_pages.py 문구 그대로).
// App.tsx가 한 번 그린다. reg 등록 부작용을 위해 ./past-store.ts를 import한다.
import { useStore } from "../../lib/store.ts";
import { liveStore } from "../../lib/live.ts";
import { otherMemoEditorNames, otherEditorNames, type Presence } from "../../lib/live-core.ts";
import { has } from "../../lib/config.ts";
import { Button } from "../../ui/button.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { HoldDeleteButton } from "./HoldDeleteButton.tsx";
import { closeDeleteDialog, deleteConfirmPhrase, moveMeetingToTrash, onDeleteConfirm, pastStore } from "./past-store.ts";
import { DELETE_TRASH_RESTORE_HINT, TRASH_RESTORE_HINT } from "./trash-copy.ts";
import { useTrashPurgePolicy } from "../new/rec-setup.ts";
import { useEffect, useRef, useState } from "react";
import { Trash2 } from "lucide-react";
import { errMsg, getJSON } from "../../lib/api.ts";
import { DangerMenuItem, MenuItem } from "../../ui/overflow-menu.tsx";
import type { Session } from "../../types.ts";

function deleteWarningNames(presence: Presence, sid: string, screen?: string) {
  return [...new Set([...otherEditorNames(presence, sid, screen), ...otherMemoEditorNames(presence, sid, screen)])];
}

export function DeleteDialog() {
  const { deleteDlg } = useStore(pastStore);
  const d = deleteDlg;
  const automaticPurge = useTrashPurgePolicy(d.open);
  const phrase = deleteConfirmPhrase(d.title, d.sid);
  const live = useStore(liveStore);
  const others = d.open && d.sid ? deleteWarningNames(live.presence, d.sid, live.me?.screen) : [];

  return (
    <Dialog
      open={d.open}
      onOpenChange={(open) => {
        if (!open) closeDeleteDialog();
      }}
      title="이 회의를 삭제할까요?"
      description={
        <>
          {automaticPurge ? DELETE_TRASH_RESTORE_HINT : TRASH_RESTORE_HINT}{" "}
          <strong>{has("wiki-menu") ? "내려받은 파일과 위키에 반영한 회의록은 지우지 않습니다." : "내려받은 파일은 지우지 않습니다."}</strong>
        </>
      }
      footer={
        <>
          <Button variant="secondary" onClick={closeDeleteDialog}>취소</Button>
          <HoldDeleteButton key={d.sid} busy={d.busy} onConfirm={() => void onDeleteConfirm()} />
        </>
      }
    >
      <div className="flex flex-col gap-2">
        {others.length > 0 ? (
          <p role="alert" className="text-(length:--rm-size-control) text-danger">{`${others.join(", ")}님이 편집 중입니다. 삭제해도 휴지통으로 옮겨지며, 편집 내용은 보존됩니다.`}</p>
        ) : null}
        <p className="text-(length:--rm-size-control) text-fg-muted">삭제할 회의 <strong className="ml-1 text-fg">{phrase}</strong></p>
        {d.error ? <p role="alert" className="text-(length:--rm-size-control) text-danger">{d.error}</p> : null}
      </div>
    </Dialog>
  );
}

export function DeleteMenuItem({ sid, title }: { sid: string; title: string }) {
  const [expanded, setExpanded] = useState(false);
  const automaticPurge = useTrashPurgePolicy(expanded);
  const live = useStore(liveStore);
  const others = expanded ? deleteWarningNames(live.presence, sid, live.me?.screen) : [];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const lifetime = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, [sid]);

  async function moveToTrash() {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try {
      const data = await getJSON<{ session?: Session }>("/api/meetings/session?id=" + encodeURIComponent(sid));
      if (signal.aborted) return;
      await moveMeetingToTrash(sid, data.session?.title ?? "");
    } catch (err) {
      if (!signal.aborted) setError(errMsg(err));
    } finally {
      pending.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  return (
    <>
      <DangerMenuItem aria-expanded={expanded} onSelect={(event) => {
        event.preventDefault();
        if (!busy) setExpanded(!expanded);
      }}>
        <Trash2 />삭제
      </DangerMenuItem>
      {expanded ? (
        <>
          <MenuItem asChild disabled={busy} onSelect={(event) => event.preventDefault()}>
            <HoldDeleteButton busy={busy} onConfirm={() => void moveToTrash()} className="w-full" />
          </MenuItem>
          <p className="px-2 pt-1 pb-1 text-(length:--rm-size-small) text-fg-muted">삭제할 회의 <strong>{deleteConfirmPhrase(title, sid)}</strong></p>
          <p className="px-2 pb-1 text-(length:--rm-size-small) text-fg-muted">{automaticPurge ? DELETE_TRASH_RESTORE_HINT : TRASH_RESTORE_HINT}</p>
          {others.length > 0 ? (
            <p role="alert" className="px-2 pb-1 text-(length:--rm-size-small) text-danger">{`${others.join(", ")}님이 편집 중입니다. 편집 내용은 보존됩니다.`}</p>
          ) : null}
          {error ? <p role="alert" className="px-2 pb-1 text-(length:--rm-size-label) text-danger">{error}</p> : null}
        </>
      ) : null}
    </>
  );
}
