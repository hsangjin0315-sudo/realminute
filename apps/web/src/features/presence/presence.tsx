import type { CSSProperties, ReactNode } from "react";
import { cn } from "../../lib/cn.ts";
import { liveStore } from "../../lib/live.ts";
import { editorsOf, memoEditorsOf, screenName, fieldActivity, fieldHolders, initials, peopleOf, personColor, viewersOf, type Person } from "../../lib/live-core.ts";
import { useStore } from "../../lib/store.ts";
import { openDetail, pastStore } from "../past/past-store.ts";
import { startPresence } from "./report.ts";
import { lockHint, typingLabel } from "./typing-core.ts";
import { lockHintId, useLockedBy, useTypists } from "./typing.ts";

export { startPresence };

/** 지금 노트의 칸마다 입력 중인 다른 사람. */
export function useFieldHolders(): Map<string, Person[]> {
  const live = useStore(liveStore);
  const { viewSid } = useStore(pastStore);
  return fieldHolders(live.presence, viewSid, live.me?.screen ?? live.me?.who);
}

/** 칸을 감싼 요소에 줄 테두리 색. 사람이 여럿이면 첫 사람 색. */
export function ringStyle(people: Person[] | undefined): CSSProperties | undefined {
  return people?.length ? { boxShadow: `0 0 0 2px ${personColor(people[0].color)}` } : undefined;
}

/** 테두리 오른쪽 위의 이름표. 색만으로 구분하지 않도록 이름을 함께 보인다. */
export function PresenceTag({ people, text }: { people: Person[] | undefined; text?: string }) {
  if (!people?.length) return null;
  return (
    <span
      aria-hidden
      className="pointer-events-none absolute -top-2.5 right-1 z-10 max-w-[60%] truncate rounded-sm px-1.5 py-px text-(length:--rm-size-small) font-medium leading-4 text-canvas"
      style={{ background: personColor(people[0].color) }}
    >
      {text ?? people.map((p) => p.name).join(", ")}
    </span>
  );
}

/** 칸 하나를 감싼다. 감싸개는 늘 그려서, 테두리가 생기고 사라져도 안의 입력칸이 새로 만들어지지 않는다(한글 조합 보호). */
export function Ring({ field, holders, className, children }: {
  field: string; holders: Map<string, Person[]>; className?: string; children: ReactNode;
}) {
  const typists = useTypists(field);
  const locked = useLockedBy(field);
  const people = typists.length ? typists : holders.get(field);
  const names = people?.map((p) => p.name).join(", ");
  return (
    <div data-presence={field} className={cn("group/ring relative rounded-sm", className)} style={ringStyle(people)}>
      <PresenceTag people={people} text={typists.length ? typingLabel(typists) : undefined} />
      {names ? <span className="sr-only">{typists.length ? `${names}님이 입력 중` : `${names}님이 이 칸에 있습니다`}</span> : null}
      {children}
      {locked.length ? (
        <p id={lockHintId(field)} role="status" className="hidden px-2.5 pt-0.5 text-(length:--rm-size-label) leading-snug text-fg-muted group-focus-within/ring:block">
          {lockHint(locked)}
        </p>
      ) : null}
    </div>
  );
}

function Avatar({ person, size = "md", recording }: { person: Person; size?: "md" | "sm"; recording?: boolean }) {
  return (
    <span
      aria-hidden
      className={cn(
        "relative flex shrink-0 items-center justify-center rounded-full font-semibold text-canvas ring-2 ring-canvas",
        size === "md" ? "size-8 text-(length:--rm-size-small)" : "size-4 text-(length:--rm-size-avatar)",
      )}
      style={{ background: personColor(person.color) }}
    >
      {size === "md" ? initials(person.name) : null}
      {recording ? <span className="absolute right-0 bottom-0 size-2.5 rounded-full bg-[var(--c-rec)] ring-2 ring-canvas motion-safe:animate-pulse" /> : null}
    </span>
  );
}

const MAX_AVATARS = 4;

/** 머리글 오른쪽 위: 지금 접속한 다른 사람. 누르면 그 사람이 보는 회의를 연다. */
export function PresenceBar() {
  const live = useStore(liveStore);
  const { sessions } = useStore(pastStore);
  if (live.link !== "up") return null;
  const isRecording = (p: Person) => !!p.recording && !p.recording.paused;
  const self = live.me?.screen ?? live.me?.who;
  const people = peopleOf(live.presence)
    .filter((p) => (p.screen ?? p.who) !== self || isRecording(p))
    .sort((a, b) => Number(isRecording(b)) - Number(isRecording(a)));
  if (!people.length) return null;
  const titleOf = (sid: string) => sessions.find((s) => s.session_id === sid)?.title || live.sessions[sid]?.title || "회의";
  const describe = (p: Person) => isRecording(p) && p.recording
    ? `${p.name} · ${titleOf(p.recording.sid)} · 녹음 중`
    : p.sid ? `${p.name} · ${titleOf(p.sid)} · ${fieldActivity(p.field)}` : `${p.name} · 목록 보는 중`;
  const shown = people.slice(0, MAX_AVATARS);
  const rest = people.slice(MAX_AVATARS);
  return (
    <ul aria-label={`지금 접속한 사람 ${people.length}명`} className="flex items-center -space-x-0.5">
      {shown.map((p) => {
        const sid = p.recording?.sid || p.sid;
        return <li key={p.screen ?? p.who}>
          <button
            type="button"
            title={describe(p)}
            aria-label={describe(p)}
            disabled={!sid}
            onClick={() => sid && void openDetail(sid)}
            className="block rounded-full max-sm:p-1.5 transition-transform enabled:hover:z-10 enabled:hover:scale-110"
          >
            <Avatar person={p} recording={isRecording(p)} />
          </button>
        </li>;
      })}
      {rest.length ? (
        <li
          title={rest.map(describe).join("\n")}
          className="flex size-8 items-center justify-center rounded-full bg-hover text-(length:--rm-size-small) font-semibold text-fg-muted ring-2 ring-canvas"
        >
          {`+${rest.length}`}
        </li>
      ) : null}
    </ul>
  );
}

export function RowActivity({ sid }: { sid: string }) {
  const { presence, me } = useStore(liveStore);
  const viewers = viewersOf(presence, sid, me?.screen ?? me?.who);
  const minutes = editorsOf(presence, sid);
  const memos = memoEditorsOf(presence, sid).filter((p) => !p.screen || !minutes.some((e) => e.screen === p.screen));
  const names = (people: { name: string; screen?: string }[]) => people.map((p) =>
    p.screen && p.screen === me?.screen ? "나" : `${screenName(p.name, p.screen)}님`).join(", ");
  const activity = [
    minutes.length && `${names(minutes)} 회의록 고치는 중`,
    memos.length && `${names(memos)} 메모 쓰는 중`,
  ].filter(Boolean).join(" · ");
  if (!activity && !viewers.length) return null;
  const editors = [...minutes, ...memos];
  const otherViewers = viewers.filter((p) => !editors.some((e) =>
    e.screen && p.screen ? e.screen === p.screen : e.name === p.name));
  const viewing = otherViewers.map((p) => `${p.name} ${fieldActivity(p.field)}`).join(", ");
  return (
    <span title={[activity, viewing].filter(Boolean).join(" · ")} className="flex min-w-0 items-center gap-1 leading-4">
      {viewers.length > 0 && <span className="flex shrink-0 -space-x-1">
        {viewers.slice(0, MAX_AVATARS).map((p) => <Avatar key={p.screen ?? p.who} person={p} size="sm" />)}
      </span>}
      {activity && <span className="truncate text-(length:--rm-size-small) text-brand">{activity}</span>}
      {viewing && <span className="sr-only">{viewing}</span>}
    </span>
  );
}
