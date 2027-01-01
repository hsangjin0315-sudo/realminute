import { createStore, useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Dot, ProgressRing } from "../../ui/status.tsx";
import { ACTION_LABEL, deviceNotices, noticeView, type DeviceNotice, type NoticeAction, type NoticeView } from "./device-notices.ts";
import { useDevice, useNoteView } from "./device-hooks.ts";
import type { DeviceMeeting, NoteView } from "../note/device.ts";
import { noticeAction, noticeAudio } from "./flow.ts";

export const noticeDomId = (key: string) => `device-notice-${encodeURIComponent(key)}`;

export function showNotice(key: string): void {
  const el = document.getElementById(noticeDomId(key));
  el?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  el?.focus({ preventScroll: true });
}

export async function saveAudio(key: string) {
  const file = await noticeAudio(key);
  if (!file) return;
  const url = URL.createObjectURL(file);
  const a = document.createElement("a");
  a.href = url;
  a.download = file.name;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export const saveFailure = createStore<{ key: string | null }>({ key: null });
export const SAVE_FAILED_TEXT = "음성 파일을 만들지 못했습니다. 이 기기에 녹음을 보관 중입니다.";

export const saveNoticeAudio = (key: string) => void saveAudio(key).then(
  () => { if (saveFailure.get().key === key) saveFailure.set({ key: null }); },
  () => saveFailure.set({ key }),
);

export function runDeviceAction(key: string, action: NoticeAction) {
  if (action === "save") saveNoticeAudio(key);
  else void noticeAction(key, action);
}
const run = runDeviceAction;

const SPIN = new Set(["sending", "cloud-wait"]);

function Detail({ text }: { text: string }) {
  return (
    <details className="text-(length:--rm-size-label) text-fg-muted">
      <summary className="cursor-pointer max-sm:min-h-11">자세히</summary>
      <p className="break-words">{text}</p>
    </details>
  );
}

function Row({ n, v }: { n: DeviceNotice; v: NoticeView }) {
  const saveFailed = useStore(saveFailure, (f) => f.key === n.key);
  const checking = n.state.kind === "cloud-lost" && n.state.server === "checking";
  const mark = SPIN.has(n.state.kind) || checking
    ? <ProgressRing mode="spin" className="mt-0.5 size-3.5" />
    : <Dot tone={v.tone === "neutral" ? "neutral" : v.tone} className="mt-[7px]" />;
  return (
    <li id={noticeDomId(n.key)} tabIndex={-1} className="flex flex-wrap items-start gap-x-2.5 gap-y-1 text-(length:--rm-size-label) leading-relaxed text-fg-muted outline-none">
      {mark}
      <div className="min-w-0 flex-1 basis-48">
        <p><span className="font-medium text-fg">{n.meeting.label || n.what}</span> · {v.body}{saveFailed ? ` ${SAVE_FAILED_TEXT}` : ""}</p>
        {v.detail ? <Detail text={v.detail} /> : null}
      </div>
      {v.actions.map((a) => (
        <Button key={a} size="sm" variant={a === "discard" ? "danger" : "secondary"} className="shrink-0 max-sm:min-h-11" onClick={() => run(n.key, a)}>{ACTION_LABEL[a]}</Button>
      ))}
    </li>
  );
}

const here = (d: DeviceMeeting, view: NoteView, n: DeviceNotice) =>
  n.meeting.sid == null
    ? d.at === "local" || view.kind === "local"
    : (d.at === "meeting" && d.sid === n.meeting.sid) || (view.kind === "meeting" && view.sid === n.meeting.sid);

export function DeviceNotices() {
  const { items } = useStore(deviceNotices);
  const d = useDevice();
  const view = useNoteView();
  const rows = Object.values(items).filter((n) => here(d, view, n)).map((n) => ({ n, v: noticeView(n) }))
    .filter(({ v }) => !v.needsPerson);
  if (rows.length === 0) return null;
  return (
    <ul aria-label="이 기기의 녹음" className="space-y-1.5 pb-2">
      {rows.map(({ n, v }) => <Row key={n.key} n={n} v={v} />)}
    </ul>
  );
}

export const DeviceRow = Row;
