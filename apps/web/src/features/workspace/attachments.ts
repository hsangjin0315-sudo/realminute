import { useCallback, useEffect, useRef, useState } from "react";
import { deleteJSON, errMsg, getJSON, q } from "../../lib/api.ts";
import { onLive } from "../../lib/live.ts";
import { heldNotice, putMeetingFiles } from "../../lib/meeting-files.ts";
import { meetingScope } from "../../lib/store.ts";
import { wsStore } from "./workspace-store.ts";

export function attachmentName(id: string): string {
  const tail = id.split("/").pop() ?? "";
  return tail || id;
}

export function attachmentUrl(sid: string, id: string): string {
  return `/api/meetings/attachment?${q({ session_id: sid, attachment_id: id })}`;
}

export async function fetchAttachments(sid: string): Promise<string[]> {
  const d = await getJSON(`/api/meetings/attachments?${q({ session_id: sid })}`);
  return Array.isArray(d.attachments)
    ? d.attachments.filter((x): x is string => typeof x === "string")
    : [];
}

export async function deleteSessionAttachment(sid: string, id: string): Promise<string[]> {
  const d = await deleteJSON("/api/meetings/attachment", { session_id: sid, attachment_id: id }, "관련 자료 삭제 실패");
  return Array.isArray(d.attachments) ? d.attachments : [];
}

export interface AttachmentSync {
  fetchSeq: number;
  mutSeq: number;
  verSid: string;
  ver: number;
}

export function createAttachmentSync(): AttachmentSync {
  return { fetchSeq: 0, mutSeq: 0, verSid: "", ver: 0 };
}

export function beginAttachmentFetch(sync: AttachmentSync): number {
  sync.fetchSeq += 1;
  return sync.fetchSeq;
}

export function applyAttachmentFetch(sync: AttachmentSync, seq: number): boolean {
  return sync.fetchSeq === seq;
}

export function beginAttachmentMutation(sync: AttachmentSync): number {
  sync.mutSeq += 1;
  sync.fetchSeq += 1;
  return sync.mutSeq;
}

export function applyAttachmentMutation(sync: AttachmentSync, seq: number): boolean {
  if (sync.mutSeq !== seq) return false;
  sync.fetchSeq += 1;
  return true;
}

export function isAttachmentMutationCurrent(sync: AttachmentSync, seq: number): boolean {
  return sync.mutSeq === seq;
}

export interface AttachmentUploadSettlement {
  attachments: string[] | null;
  status: string;
  reload: boolean;
  notify: boolean;
}

export function settleAttachmentUpload(
  sync: AttachmentSync, seq: number, r: { attachments: string[] | null; failed: string[] },
): AttachmentUploadSettlement {
  const status = r.failed.join(" / ");
  if (!applyAttachmentMutation(sync, seq)) return { attachments: null, status, reload: false, notify: false };
  if (r.attachments) return { attachments: r.attachments, status, reload: false, notify: true };
  return { attachments: null, status, reload: true, notify: false };
}

export type AttachmentLiveResult =
  | { kind: "attachments"; attachments: string[] }
  | { kind: "reload" }
  | { kind: "stale" };

export function applyAttachmentLive(sync: AttachmentSync, sid: string, v: unknown, list: unknown): AttachmentLiveResult {
  if (typeof v === "number" && Number.isFinite(v)) {
    const known = sync.verSid === sid ? sync.ver : 0;
    if (v <= known) return { kind: "stale" };
    sync.verSid = sid;
    sync.ver = v;
  }
  if (Array.isArray(list)) {
    sync.fetchSeq += 1;
    sync.mutSeq += 1;
    return { kind: "attachments", attachments: list.filter((x): x is string => typeof x === "string") };
  }
  sync.mutSeq += 1;
  return { kind: "reload" };
}

export function resetSyncForNewConnection(sync: AttachmentSync): AttachmentLiveResult {
  sync.fetchSeq += 1;
  sync.mutSeq += 1;
  sync.verSid = "";
  sync.ver = 0;
  return { kind: "reload" };
}

export function applyAttachmentMessage(sync: AttachmentSync, sid: string, msg: {
  t?: unknown; session_id?: unknown; attachments?: unknown; v?: unknown;
}): AttachmentLiveResult {
  if (msg.t === "hello") return resetSyncForNewConnection(sync);
  if (msg.t !== "attachments" || String(msg.session_id ?? "") !== sid) return { kind: "stale" };
  return applyAttachmentLive(sync, sid, msg.v, msg.attachments);
}

export function useAttachments(sid: string | null | undefined, onChanged?: () => void) {
  const [attachments, setAttachments] = useState<string[]>([]);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const reload = useCallback(() => setReloadKey((k) => k + 1), []);

  const syncRef = useRef<AttachmentSync | null>(null);
  if (syncRef.current === null) syncRef.current = createAttachmentSync();

  const sidRef = useRef(sid);
  sidRef.current = sid;
  const bindingGenerationRef = useRef(0);

  useEffect(() => {
    bindingGenerationRef.current += 1;
    setStatus("");
    setAttachments([]);
    setBusy(false);
    return () => { bindingGenerationRef.current += 1; };
  }, [sid]);

  useEffect(() => {
    if (!sid) return;
    const scope = meetingScope(wsStore(), sid);
    const sync = syncRef.current!;
    let alive = true;
    const seq = beginAttachmentFetch(sync);
    fetchAttachments(sid)
      .then((list) => {
        if (!alive || !applyAttachmentFetch(sync, seq)) return;
        setAttachments(list);
        scope.set({ attachmentLoadFailure: null });
      })
      .catch((err) => {
        if (!alive || !applyAttachmentFetch(sync, seq)) return;
        scope.set({ attachmentLoadFailure: { reason: errMsg(err), retry: reload } });
      });
    return () => { alive = false; };
  }, [sid, reloadKey, reload]);

  useEffect(() => {
    if (!sid) return;
    const scope = meetingScope(wsStore(), sid);
    return () => scope.set({ attachmentLoadFailure: null });
  }, [sid]);

  const changedRef = useRef(onChanged);
  changedRef.current = onChanged;

  useEffect(() => {
    if (!sid) return;
    const sync = syncRef.current!;
    const scope = meetingScope(wsStore(), sid);
    return onLive((msg) => {
      if (!msg) return;
      const next = applyAttachmentMessage(sync, sid, msg);
      if (next.kind === "stale") return;
      if (next.kind === "attachments") {
        setAttachments(next.attachments);
        scope.set({ attachmentLoadFailure: null });
      } else {
        setReloadKey((k) => k + 1);
      }
      changedRef.current?.();
    });
  }, [sid]);

  async function upload(files: File[]) {
    if (!sid || !files.length) return { attachments: null as string[] | null, landed: 0, failed: [] as string[] };
    const opSid = sid;
    const scope = meetingScope(wsStore(), opSid);
    const opGeneration = bindingGenerationRef.current;
    const sync = syncRef.current!;
    const mseq = beginAttachmentMutation(sync);
    setBusy(true);
    const sent = await putMeetingFiles("attachment", { sid: opSid }, files, {
      onProgress: (i, n) => { if (sidRef.current === opSid && opGeneration === bindingGenerationRef.current) setStatus(n > 1 ? `올리는 중 ${i}/${n}` : "올리는 중"); },
      onLanding: () => { if (sidRef.current === opSid && opGeneration === bindingGenerationRef.current) setStatus("회의에 넣는 중"); },
    });
    const r = { attachments: sent.list, landed: sent.landed,
      failed: [...sent.failed, heldNotice("attachment", sent.held)].filter(Boolean) };
    if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return r;
    setBusy(false);
    const s = settleAttachmentUpload(sync, mseq, r);
    if (s.attachments) {
      setAttachments(s.attachments);
      scope.set({ attachmentLoadFailure: null });
    }
    setStatus(s.status);
    if (s.reload) setReloadKey((k) => k + 1);
    else if (s.notify) onChanged?.();
    return r;
  }

  async function remove(id: string): Promise<boolean> {
    if (!sid) return false;
    const opSid = sid;
    const scope = meetingScope(wsStore(), opSid);
    const opGeneration = bindingGenerationRef.current;
    const sync = syncRef.current!;
    const mseq = beginAttachmentMutation(sync);
    setBusy(true);
    try {
      const list = await deleteSessionAttachment(opSid, id);
      if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return false;
      if (applyAttachmentMutation(sync, mseq)) {
        setAttachments(list);
        scope.set({ attachmentLoadFailure: null });
      }
      setStatus("");
      return true;
    } catch (err) {
      if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return false;
      setStatus(errMsg(err));
      if (isAttachmentMutationCurrent(sync, mseq)) setReloadKey((k) => k + 1);
      return false;
    } finally {
      if (opSid === sidRef.current && opGeneration === bindingGenerationRef.current) {
        setBusy(false);
        onChanged?.();
      }
    }
  }

  return { attachments, status, busy, upload, remove };
}
