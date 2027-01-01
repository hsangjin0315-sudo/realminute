import { Card } from "@astryxdesign/core/Card";
import { Lightbox } from "@astryxdesign/core/Lightbox";
import { List, ListItem } from "@astryxdesign/core/List";
import { InternationalizationProvider } from "@astryxdesign/core/i18n";
import koKR from "@astryxdesign/core/locales/ko-KR.generated.js";
import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FileText, FileUp, Plus, Trash2 } from "lucide-react";
import { meetingScope, useStore } from "../../lib/store.ts";
import { has } from "../../lib/config.ts";
import { cn } from "../../lib/cn.ts";
import { PaneState } from "../../ui/status.tsx";
import { materialsAdded } from "../past/notice-host.ts";
import { photoUrl, settleViewerDelete, usePhotos, viewerDeleteMessage } from "./photos.ts";
import { attachmentName, attachmentUrl, useAttachments } from "./attachments.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

const ROUND = "inline-flex size-11 items-center justify-center rounded-full [&_svg]:size-5";

export function Materials() {
  const { sid, currentVersion } = useStore(wsStore());
  const op = wsOp();
  const { photos, status, busy, loadError, upload, remove, reload } = usePhotos(sid, () => void op.refreshHwpxStatus());
  const att = useAttachments(sid, () => void op.refreshHwpxStatus());
  const [open, setOpen] = useState<number | null>(null);
  const [viewerError, setViewerError] = useState<{ name: string; cause: string } | null>(null);
  const viewerLifetimeRef = useRef(0);
  const viewerRequestRef = useRef(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const attInputRef = useRef<HTMLInputElement>(null);
  useEffect(() => { materialsAdded.set({ sid: null }); }, [sid]);
  useEffect(() => {
    viewerLifetimeRef.current += 1;
    setOpen(null);
    setViewerError(null);
    return () => { viewerLifetimeRef.current += 1; };
  }, [sid]);
  const viewerCurrent = open != null && open < photos.length ? photos[open] : undefined;
  useEffect(() => {
    viewerRequestRef.current += 1;
    setViewerError(null);
  }, [viewerCurrent]);
  const handleViewerRemove = async (name: string): Promise<boolean> => {
    if (!sid) return false;
    const scope = meetingScope(wsStore(), sid);
    const lifetime = viewerLifetimeRef.current;
    const request = ++viewerRequestRef.current;
    const countAtStart = photos.length;
    setViewerError(null);
    const ok = await remove(name, (cause) => {
      if (!scope.active() || lifetime !== viewerLifetimeRef.current || request !== viewerRequestRef.current) return;
      setViewerError({ name, cause });
    });
    if (!scope.active() || lifetime !== viewerLifetimeRef.current || !ok) return false;
    setOpen((cur) => {
      if (!scope.active() || lifetime !== viewerLifetimeRef.current) return cur;
      if (cur == null) return null;
      const settled = settleViewerDelete({ ok: true, cause: "", name, count: countAtStart, index: cur });
      return settled.closeTo;
    });
    return true;
  };
  const viewerMessage = viewerDeleteMessage(viewerError?.name ?? null, viewerCurrent, viewerError?.cause ?? "");
  const closeViewer = (i: number | null) => {
    if (i == null || open == null) viewerLifetimeRef.current += 1;
    viewerRequestRef.current += 1;
    setViewerError(null);
    setOpen(i);
  };
  const retryViewerRemove = () => {
    const name = open != null && open < photos.length ? photos[open] : undefined;
    if (name != null) void handleViewerRemove(name);
  };
  if (!sid) return null;
  const noteAdded = (opSid: string) => {
    const scope = meetingScope(wsStore(), opSid);
    if (has("materials") && scope.active() && wsStore().get().currentVersion != null) materialsAdded.set({ sid: opSid });
  };
  return (
    <section aria-label="자료" className="mx-auto mt-10 max-w-[72ch] border-t border-line pt-4" data-materials>
      {!has("photo") ? null : (
        <>
          <h3 className="mt-3 type-label text-fg-faint">사진</h3>
          <ul className="mt-1.5 grid grid-cols-3 gap-1.5 sm:grid-cols-4">
            {photos.map((name, i) => (
              <li key={name}>
                <button
                  type="button"
                  aria-label={`사진 ${i + 1} 크게 보기`}
                  className="block aspect-[4/3] w-full overflow-hidden rounded-sm border border-line bg-raised focus-visible:outline-2 focus-visible:outline-brand"
                  onClick={() => closeViewer(i)}
                >
                  <img src={photoUrl(sid, name)} alt="" loading="lazy" className="h-full w-full object-cover" />
                </button>
              </li>
            ))}
            <li>
              <button
                type="button"
                aria-label="사진 추가"
                title="사진 추가"
                disabled={busy}
                className="flex aspect-[4/3] min-h-11 w-full items-center justify-center rounded-sm border border-dashed border-line-strong text-fg-faint hover:bg-hover hover:text-fg disabled:opacity-50 [&_svg]:size-5"
                onClick={() => inputRef.current?.click()}
              >
                <Plus />
              </button>
              <input
                ref={inputRef}
                type="file"
                accept="image/*"
                multiple
                className="hidden"
                aria-label="사진 선택"
                onChange={(e) => {
                  const files = Array.from(e.target.files ?? []);
                  e.target.value = "";
                  if (!files.length) return;
                  const opSid = sid;
                  void upload(files).then((r) => { if (r?.landed) noteAdded(opSid); });
                }}
              />
            </li>
          </ul>
          {status ? (
            <PaneState kind={loadError ? "error" : busy ? "loading" : "empty"} className="mt-1.5 px-0 py-0" onRetry={loadError ? () => reload() : undefined}>
              {status}
            </PaneState>
          ) : null}
          <PhotoViewer
            sid={sid}
            photos={photos}
            index={open}
            busy={busy}
            error={viewerMessage}
            onIndex={closeViewer}
            onRemove={handleViewerRemove}
            onRetry={retryViewerRemove}
          />
        </>
      )}
      <h3 className="mt-4 type-label text-fg-faint">첨부 파일</h3>
      <div className="astryx-workspace mt-1.5">
        <Card padding={0}>
          <List aria-label="첨부 파일 목록" density="compact" hasDividers>
            {att.attachments.map((id) => (
              <AttachmentRow
                key={id}
                sid={sid}
                id={id}
                busy={att.busy}
                currentVersion={currentVersion}
                onRemoved={() => materialsAdded.set({ sid: null })}
                remove={(aid) => att.remove(aid)}
              />
            ))}
            <ListItem label={(
              <button
                type="button"
                disabled={att.busy}
                className="inline-flex min-h-8 items-center gap-2 rounded-sm text-(length:--rm-size-control) text-fg-muted hover:text-fg disabled:opacity-50 max-sm:min-h-11"
                onClick={() => attInputRef.current?.click()}
              >
                <FileUp aria-hidden className="size-4" />
                첨부 파일 올리기
              </button>
            )} />
          </List>
        </Card>
        <input
          ref={attInputRef}
          type="file"
          multiple
          className="hidden"
          aria-label="첨부 파일 선택"
          onChange={(e) => {
            const files = Array.from(e.target.files ?? []);
            e.target.value = "";
            if (!files.length) return;
            const opSid = sid;
            void att.upload(files).then((r) => { if (r.landed) noteAdded(opSid); });
          }}
        />
      </div>
      {att.status ? (
        <p role="status" className="mt-1.5 text-(length:--rm-size-label) leading-snug text-fg-muted">
          {att.status}
        </p>
      ) : null}
    </section>
  );
}

function AttachmentRow({ sid, id, busy, currentVersion, onRemoved, remove }: {
  sid: string; id: string; busy: boolean; currentVersion: number | null;
  onRemoved: () => void; remove: (id: string) => Promise<boolean>;
}) {
  const [armed, setArmed] = useState(false);
  const name = attachmentName(id);
  return (
    <ListItem
      startContent={<FileText aria-hidden className="size-4 shrink-0 text-fg-faint" />}
      label={(
        <a href={attachmentUrl(sid, id)} download={name} className="block truncate text-(length:--rm-size-control) text-fg hover:underline" title={name}>
          {name}
        </a>
      )}
      endContent={(
        <button
          type="button"
          aria-label={armed ? `${name} 지우기 확인` : `${name} 지우기`}
          title={armed ? "한 번 더 누르면 지웁니다" : "지우기"}
          disabled={busy}
          className={cn(
            "inline-flex min-h-8 min-w-8 shrink-0 items-center justify-center rounded-sm text-fg-faint hover:bg-hover hover:text-fg disabled:opacity-50 max-sm:min-h-11 max-sm:min-w-11 [&_svg]:size-4",
            armed && "bg-danger/10 px-2 text-danger hover:text-danger [&_svg]:text-danger",
          )}
          onClick={() => {
            if (!armed) { setArmed(true); return; }
            void remove(id).then((ok) => {
              setArmed(false);
              if (ok && currentVersion == null) onRemoved();
            });
          }}
        >
          <Trash2 />{armed ? "지우기" : null}
        </button>
      )}
    />
  );
}

function PhotoViewer({ sid, photos, index, busy, error, onIndex, onRemove, onRetry }: {
  sid: string; photos: string[]; index: number | null; busy: boolean; error: string;
  onIndex: (i: number | null) => void; onRemove: (name: string) => Promise<boolean>; onRetry: () => void;
}) {
  const [armed, setArmed] = useState(false);
  const [dialog, setDialog] = useState<HTMLDialogElement | null>(null);
  const media = useMemo(() => photos.map((name, i) => ({ src: photoUrl(sid, name), alt: `사진 ${i + 1}` })), [sid, photos]);
  const current = index == null || photos.length === 0 ? null : Math.min(index, photos.length - 1);
  const name = current == null ? null : photos[current];
  useEffect(() => setArmed(false), [name, error]);
  return (
    <InternationalizationProvider locale="ko-KR" messages={{ "ko-KR": koKR }}>
      <Lightbox
        ref={setDialog}
        isOpen={current != null}
        onOpenChange={(isOpen) => { if (!isOpen) onIndex(null); }}
        media={media}
        index={current ?? 0}
        onIndexChange={onIndex}
        hasZoom
      />
      {dialog && name != null ? createPortal(
        <div className="pointer-events-none absolute inset-x-3 top-[max(12px,env(safe-area-inset-top))] z-10 flex flex-col items-end gap-2 pr-12">
          <button
            type="button"
            aria-label={armed ? "사진 지우기 확인" : "사진 지우기"}
            title={armed ? "한 번 더 누르면 지웁니다" : "지우기"}
            disabled={busy}
            className={cn(ROUND, "pointer-events-auto text-white disabled:opacity-45",
              armed ? "w-auto gap-1.5 bg-rec px-4 text-(length:--rm-size-control) font-medium" : "bg-black/65 hover:bg-black/85")}
            onClick={() => {
              if (!armed) { setArmed(true); return; }
              void onRemove(name);
            }}
          >
            <Trash2 />{armed ? "지우기" : null}
          </button>
          {error ? (
            <p role="status" className="pointer-events-auto max-w-sm rounded-md bg-black/85 px-3 py-2 text-(length:--rm-size-label) leading-snug text-white">
              사진을 지우지 못했습니다. {error}{" "}
              <button type="button" className="underline" onClick={onRetry}>다시 시도</button>
            </p>
          ) : null}
        </div>,
        dialog,
      ) : null}
    </InternationalizationProvider>
  );
}
