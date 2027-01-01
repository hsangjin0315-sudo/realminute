import { liveStore, onLive, sendLive } from "../../lib/live.ts";
import { peopleOf, type Person } from "../../lib/live-core.ts";
import { toast } from "../../lib/toast.ts";
import { flowStore } from "../new/flow-store.ts";
import { noteStore } from "../note/note-store.ts";
import { pastStore } from "../past/past-store.ts";
import { startTyping } from "./typing.ts";

let desktop: MediaQueryList | undefined;

function currentSid(): string {
  if (pastStore.get().mobileView === "list" && desktop?.matches === false) return "";
  const note = noteStore.get();
  return pastStore.get().viewSid ?? (note.mode === "meeting" && note.sid ? note.sid : "");
}

function currentField(): string {
  const el = document.activeElement instanceof Element ? document.activeElement.closest("[data-presence]") : null;
  return el?.getAttribute("data-presence") ?? "";
}

let last = "";
let started = false;

function snapshot() {
  const sid = currentSid();
  const field = sid ? currentField() : "";
  const { isRecording, paused, backupOf, recordingSid, preparedSid } = flowStore.get();
  const meeting = backupOf ?? recordingSid ?? preparedSid;
  const recording = isRecording && meeting ? { sid: meeting, paused } : undefined;
  const message = { t: "focus", sid, field, ...(recording ? { recording } : {}) };
  return { message, key: JSON.stringify(message) };
}

function report(): void {
  const { message, key } = snapshot();
  if (key !== last && sendLive(message)) last = key;
}

export function startPresence(): void {
  if (started) return;
  started = true;
  startTyping();
  let queued = false;
  const soon = () => {
    if (queued) return;
    queued = true;
    window.setTimeout(() => {
      queued = false;
      report();
    }, 0);
  };
  let observed = "";
  let wasRecording = flowStore.get().isRecording;
  let watching = "";
  let remote = new Map<string, Person>();
  let recorders = new Set<string>();
  function updateRemote(announce: boolean) {
    const sid = currentSid();
    const { me, presence } = liveStore.get();
    const people = sid && me ? peopleOf(presence).filter((person) => person.who !== me.who) : [];
    const next = new Map(people.filter((person) => person.sid === sid).map((person) => [person.who, person]));
    const active = people.filter((person) => person.recording?.sid === sid);
    const nextRecorders = new Set(active.map((person) => person.who));
    if (announce && sid && sid === watching) {
      const detail = pastStore.get().sessions.find((row) => row.session_id === sid)?.title || "제목 없는 회의";
      for (const [who, person] of next) if (!remote.has(who)) toast(`${person.name}님이 회의에 참여했습니다.`, "meeting", { sid, detail });
      for (const [who, person] of remote) if (!next.has(who)) toast(`${person.name}님이 회의에서 나갔습니다.`, "meeting", { sid, detail });
      for (const person of active) {
        if (!person.recording?.paused && !recorders.has(person.who)) {
          toast(`${person.name}님이 녹음을 시작했습니다.`, "meeting");
        }
      }
    }
    watching = sid;
    remote = next;
    recorders = nextRecorders;
  }
  const checkStores = () => {
    const { message, key } = snapshot();
    const recording = flowStore.get().isRecording;
    if (recording && !wasRecording) toast("녹음을 시작했습니다.", "meeting");
    wasRecording = recording;
    if (message.sid !== watching) updateRemote(false);
    if (key === observed) return;
    observed = key;
    if (key !== last) soon();
  };
  document.addEventListener("focusin", soon);
  document.addEventListener("focusout", soon);
  desktop = window.matchMedia?.("(min-width: 1024px)");
  desktop?.addEventListener("change", checkStores);
  pastStore.subscribe(checkStores);
  flowStore.subscribe(checkStores);
  noteStore.subscribe(checkStores);
  onLive((msg) => {
    if (msg.t === "closed") {
      last = "";
      updateRemote(false);
    } else if (msg.t === "hello") {
      updateRemote(false);
      soon();
    } else if (msg.t === "presence") {
      updateRemote(true);
    }
  });
}
