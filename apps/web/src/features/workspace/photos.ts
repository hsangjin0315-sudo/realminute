// 현장 사진 목록·올리기·지우기. 회의록 칸의 「자료」 묶음과 녹음 중 촬영 단추가 함께 쓴다.
// 사진은 HWPX 끝 쪽 「현장 사진」에만 들어가고 작성·검토 모델에는 넘기지 않는다.
import { useEffect, useRef, useState } from "react";
import { errMsg, getJSON, postJSON, q } from "../../lib/api.ts";
import { onLive } from "../../lib/live.ts";
import { heldNotice, putMeetingFiles } from "../../lib/meeting-files.ts";

export function photoUrl(sid: string, name: string): string {
  return `/api/meetings/photo?${q({ session_id: sid, photo: name })}`;
}

// 녹음 중 촬영 단추의 장수. 화면이 다시 그려져도(목록 갔다 돌아오기 등) 회의별로 이어지도록 모듈에 둔다.
// 페이지를 새로 고치면 0부터 다시 센다(서버 사진 목록과 맞추지 않는다).
const takenCounts = new Map<string, number>();

export function takenCount(sid: string): number {
  return takenCounts.get(sid) ?? 0;
}

export function addTaken(sid: string, n: number): number {
  const next = takenCount(sid) + Math.max(0, n);
  takenCounts.set(sid, next);
  return next;
}

/** 사진 목록을 읽는다. 실패하면 사유가 담긴 채로 던진다. */
export async function fetchPhotos(sid: string): Promise<string[]> {
  const d = await getJSON(`/api/meetings/photos?${q({ session_id: sid })}`);
  return Array.isArray(d.photos) ? d.photos : [];
}

/** 목록 읽기와 live 알림, 올리기/지우기가 겹칠 때 어느 것을 남길지 정하는 작은 상태. */
export interface PhotoSync {
  fetchSeq: number;
  mutSeq: number;
  verSid: string;
  ver: number;
}

export function createPhotoSync(): PhotoSync {
  return { fetchSeq: 0, mutSeq: 0, verSid: "", ver: 0 };
}

/** 한 목록 읽기를 시작한다. 돌려준 번호로, 끝난 읽기가 최신인지 따진다. */
export function beginPhotoFetch(sync: PhotoSync): number {
  sync.fetchSeq += 1;
  return sync.fetchSeq;
}

/** 끝난 읽기가 살아있는 최신 읽기면 true. 묵은 읽기(성공·실패 모두)는 버린다. */
export function applyPhotoFetch(sync: PhotoSync, seq: number): boolean {
  return sync.fetchSeq === seq;
}

/** 한 올리기/지우기를 시작한다. 시작과 동시에 묵은 읽기를 무효화하고, 끝난 응답이
 *  최신 바꾸기인지 따지는 번호를 돌려준다. 뒤에 오는 live와 다른 바꾸기가 이 번호를 밀어낸다. */
export function beginPhotoMutation(sync: PhotoSync): number {
  sync.mutSeq += 1;
  sync.fetchSeq += 1;
  return sync.mutSeq;
}

/** 끝난 바꾸기가 살아있는 최신 바꾸기면 true. 묵은 응답(늦게 도착한 올리기 등)은
 *  버리고, 받아들인 응답은 겹친 묵은 읽기를 무효화한다. */
export function applyPhotoMutation(sync: PhotoSync, seq: number): boolean {
  if (sync.mutSeq !== seq) return false;
  sync.fetchSeq += 1;
  return true;
}

/** 끝난 바꾸기가 최신인지, 목록을 건드리지 않고 따진다. 지우기 실패처럼
 *  내놓을 목록이 없을 때, 겹친 읽기를 되살릴 다시 읽기가 필요한지 정한다. */
export function isPhotoMutationCurrent(sync: PhotoSync, seq: number): boolean {
  return sync.mutSeq === seq;
}

export interface PhotoUploadSettlement {
  photos: string[] | null;
  status: string;
  reload: boolean;
  notify: boolean;
}

/** 올리기 마무리를 푼다. 목록을 쓸 권한과 끝난 알림은 따로 둔다: 자기 방송이
 *  먼저 닿아 묵은 번호가 돼도 진행 문구는 지우고 실패 사유는 알린다. 목록은
 *  최신일 때만 쓰고, 쓸 목록이 없으면 겹친 읽기를 되살릴 다시 읽기를 켠다. */
export function settlePhotoUpload(sync: PhotoSync, seq: number, r: { photos: string[] | null; failed: string[] }): PhotoUploadSettlement {
  const status = r.failed.join(" / ");
  if (!applyPhotoMutation(sync, seq)) return { photos: null, status, reload: false, notify: false };
  if (r.photos) return { photos: r.photos, status, reload: false, notify: true };
  return { photos: null, status, reload: true, notify: false };
}

export type PhotoLiveResult =
  | { kind: "photos"; photos: string[] }
  | { kind: "reload" }
  | { kind: "stale" };

/** live로 온 사진 알림을 합친다. 묵은 읽기를 먼저 무효화하고, 번호가 뒤처진
 *  목록은 버린다. 번호가 없으면(구서버) 다시 읽기로 넘긴다. */
export function applyPhotoLive(sync: PhotoSync, sid: string, v: unknown, photos: unknown): PhotoLiveResult {
  if (typeof v === "number" && Number.isFinite(v)) {
    const known = sync.verSid === sid ? sync.ver : 0;
    if (v <= known) return { kind: "stale" };
    sync.verSid = sid;
    sync.ver = v;
  }
  if (Array.isArray(photos)) {
    sync.fetchSeq += 1;
    sync.mutSeq += 1;
    return { kind: "photos", photos: photos.filter((x): x is string => typeof x === "string") };
  }
  sync.mutSeq += 1;
  return { kind: "reload" };
}

/** A new connection may belong to a restarted server with reset counters.
 *  Invalidate pending reads before requesting an authoritative list. */
export function applyPhotoMessage(sync: PhotoSync, sid: string, msg: {
  t?: unknown; session_id?: unknown; photos?: unknown; v?: unknown;
}): PhotoLiveResult {
  if (msg.t === "hello") {
    sync.fetchSeq += 1;
    sync.mutSeq += 1;
    sync.verSid = "";
    sync.ver = 0;
    return { kind: "reload" };
  }
  if (msg.t !== "photos" || String(msg.session_id ?? "") !== sid) return { kind: "stale" };
  return applyPhotoLive(sync, sid, msg.v, msg.photos);
}

export interface PhotoViewerDelete {
  closeTo: number | null;
  error: string;
  errorFor: string | null;
}

export function settleViewerDelete(args: {
  ok: boolean; cause: string; name: string; count: number; index: number | null;
}): PhotoViewerDelete {
  if (!args.ok) return { closeTo: null, error: args.cause, errorFor: args.name };
  if (args.index == null || args.count <= 1) return { closeTo: null, error: "", errorFor: null };
  return { closeTo: Math.min(args.index, args.count - 2), error: "", errorFor: null };
}

export function viewerDeleteMessage(
  errorFor: string | null, current: string | undefined, error: string,
): string {
  if (!error || errorFor == null || errorFor !== current) return "";
  return error;
}

export function usePhotos(sid: string | null | undefined, onChanged?: () => void) {
  const [photos, setPhotos] = useState<string[]>([]);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);

  const syncRef = useRef<PhotoSync | null>(null);
  if (syncRef.current === null) syncRef.current = createPhotoSync();

  const sidRef = useRef(sid);
  sidRef.current = sid;
  const bindingGenerationRef = useRef(0);

  // Each visit has its own lifetime, even when returning to the same meeting.
  // Recovery reads and live broadcasts must not end that lifetime or clear errors.
  useEffect(() => {
    bindingGenerationRef.current += 1;
    setStatus("");
    setBusy(false);
    return () => { bindingGenerationRef.current += 1; };
  }, [sid]);

  useEffect(() => {
    setPhotos([]);
    setLoadError(false);
  }, [sid]);

  useEffect(() => {
    setLoadError(false);
    if (!sid) return;
    const sync = syncRef.current!;
    let alive = true;
    const seq = beginPhotoFetch(sync);
    fetchPhotos(sid)
      .then((list) => { if (alive && applyPhotoFetch(sync, seq)) setPhotos(list); })
      .catch((err) => { if (alive && applyPhotoFetch(sync, seq)) { setStatus(errMsg(err)); setLoadError(true); } });
    return () => { alive = false; };
  }, [sid, reloadKey]);

  const changedRef = useRef(onChanged);
  changedRef.current = onChanged;

  useEffect(() => {
    if (!sid) return;
    const sync = syncRef.current!;
    return onLive((msg) => {
      if (!msg) return;
      const next = applyPhotoMessage(sync, sid, msg);
      if (next.kind === "stale") return;
      if (next.kind === "photos") {
        setPhotos(next.photos);
        setLoadError(false);
      } else {
        setReloadKey((k) => k + 1);
      }
      try { changedRef.current?.(); } catch { /* 다음 읽기에서 바로잡힌다 */ }
    });
  }, [sid]);

  function reload() {
    setStatus("");
    setReloadKey((k) => k + 1);
  }

  async function upload(files: File[]) {
    if (!sid || !files.length) return null;
    const opSid = sid;
    const opGeneration = bindingGenerationRef.current;
    const sync = syncRef.current!;
    const mseq = beginPhotoMutation(sync);
    setBusy(true);
    const sent = await putMeetingFiles("photo", { sid: opSid }, files, {
      onProgress: (i, n) => { if (sidRef.current === opSid && opGeneration === bindingGenerationRef.current) setStatus(n > 1 ? `올리는 중 ${i}/${n}` : "올리는 중"); },
      onLanding: () => { if (sidRef.current === opSid && opGeneration === bindingGenerationRef.current) setStatus("회의에 넣는 중"); },
    });
    const r = { photos: sent.list, landed: sent.landed, failed: [...sent.failed, heldNotice("photo", sent.held)].filter(Boolean) };
    if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return r;
    setBusy(false);
    const s = settlePhotoUpload(sync, mseq, r);
    if (s.photos) { setPhotos(s.photos); setLoadError(false); }
    setStatus(s.status);
    if (s.reload) setReloadKey((k) => k + 1);
    else if (s.notify) onChanged?.();
    return r;
  }

  async function remove(name: string, onFailure?: (cause: string) => void): Promise<boolean> {
    if (!sid) return false;
    const opSid = sid;
    const opGeneration = bindingGenerationRef.current;
    const sync = syncRef.current!;
    const mseq = beginPhotoMutation(sync);
    setBusy(true);
    try {
      const d = await postJSON("/api/meetings/photo/delete", { session_id: opSid, photo: name });
      if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return false;
      // The deletion succeeded in this visit. Its own live broadcast may already have
      // replaced the list, so only the returned list waits on the mutation order.
      if (applyPhotoMutation(sync, mseq)) {
        setPhotos(Array.isArray(d.photos) ? d.photos : []);
        setLoadError(false);
      }
      setStatus("");
      return true;
    } catch (err) {
      if (opSid !== sidRef.current || opGeneration !== bindingGenerationRef.current) return false;
      const cause = errMsg(err);
      setStatus(cause);
      onFailure?.(cause);
      if (isPhotoMutationCurrent(sync, mseq)) setReloadKey((k) => k + 1);
      return false;
    } finally {
      if (opSid === sidRef.current && opGeneration === bindingGenerationRef.current) {
        setBusy(false);
        onChanged?.();
      }
    }
  }

  return { photos, status, busy, loadError, upload, remove, reload };
}
