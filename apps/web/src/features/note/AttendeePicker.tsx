import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useState, type FormEvent } from "react";
import { Building2, ChevronDown, Clock3, Plus, Search, Sparkles, Users, X } from "lucide-react";
import { Button } from "../../ui/button.tsx";
import { Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { NoticeRetry } from "../../ui/status.tsx";
import {
  attendeeDirectoryFailure, attendeeKey, directoryAttendees, editAttendees, GUEST_FIELD_LIMIT, loadAttendeeDirectory, loadRecentCombinations,
  PARTICIPANTS_LIMIT, recentCombinationsFailure, validAttendeeField, type Attendee, type Directory,
} from "./attendee-picker.ts";
import { attendeeRecommendations, attendeesStillVisible, loadPrepSessions, prepRecommendationsFailure, type SuggestedAttendee } from "./prep-recommendations.ts";
import { usePrepCheck } from "./use-prep-check.ts";
import "./attendee-picker.css";

const views = [
  { id: "organization", label: "조직도", icon: Building2 },
  { id: "search", label: "검색", icon: Search },
  { id: "recommended", label: "추천", icon: Sparkles },
  { id: "recent", label: "최근 조합", icon: Clock3 },
] as const;

type Request<T> = { kind: "loading" } | { kind: "failed"; error: string } | { kind: "ready"; value: T };

function useRequest<T>(load: (signal: AbortSignal) => Promise<T>, failure: (err: unknown) => string) {
  const [request, setRequest] = useState<Request<T>>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timeout = window.setTimeout(() => controller.abort(), 10_000);
    void load(controller.signal).then(
      value => { if (active) setRequest({ kind: "ready", value }); },
      err => { if (active) setRequest({ kind: "failed", error: failure(err) }); },
    ).finally(() => window.clearTimeout(timeout));
    return () => {
      active = false;
      controller.abort();
      window.clearTimeout(timeout);
    };
  }, [load, failure, attempt]);
  return {
    request,
    retry() {
      setRequest({ kind: "loading" });
      setAttempt(current => current + 1);
    },
  };
}

type Selection = ReadonlyMap<string, Attendee>;
type DirectoryPerson = ReturnType<typeof directoryAttendees>[number];

function PersonRow({ person, showDepartment, selected, toggle }: {
  person: DirectoryPerson; showDepartment?: boolean; selected: Selection; toggle: (people: Attendee[]) => void;
}) {
  const detail = [showDepartment ? person.department : "", person.role].filter(Boolean).join(" · ");
  return (
    <label className="attendee-check">
      <input type="checkbox" checked={selected.has(attendeeKey(person.attendee))} onChange={() => toggle([person.attendee])} />
      <span><strong>{person.name}</strong>{detail ? <small>{detail}</small> : null}</span>
    </label>
  );
}

function Department({ name, people, initiallyOpen, selected, toggle }: {
  name: string; people: DirectoryPerson[]; initiallyOpen: boolean; selected: Selection; toggle: (people: Attendee[]) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(initiallyOpen);
  const count = people.filter(person => selected.has(attendeeKey(person.attendee))).length;
  return (
    <div>
      <div className="attendee-department">
        <button type="button" className="attendee-department-name"
          aria-expanded={open} aria-controls={id} onClick={() => setOpen(current => !current)}>
          <ChevronDown aria-hidden="true" /><strong>{name}</strong><small>{count}/{people.length}명</small>
        </button>
        <label className="attendee-check attendee-all">
          <input type="checkbox" aria-label={`${name} 전체 선택`} checked={count === people.length}
            ref={element => { if (element) element.indeterminate = count > 0 && count < people.length; }}
            onChange={() => toggle(people.map(person => person.attendee))} />
          전체
        </label>
      </div>
      <div id={id} className="attendee-members" hidden={!open}>
        {open ? people.map(person => <PersonRow key={attendeeKey(person.attendee)} {...{ person, selected, toggle }} />) : null}
      </div>
    </div>
  );
}

function RecommendedList({ directory, title, selected, toggle }: {
  directory: Directory | null; title: string; selected: Selection; toggle: (people: Attendee[]) => void;
}) {
  const { request, retry } = useRequest(loadPrepSessions, prepRecommendationsFailure);
  if (request.kind === "loading") return <p role="status">참석자 추천을 불러오는 중입니다.</p>;
  if (request.kind === "failed") {
    return <p role="alert">{request.error} <NoticeRetry onRetry={retry}>다시 불러오기</NoticeRetry></p>;
  }
  const suggestions = attendeeRecommendations(request.value, title, directory);
  if (!suggestions.length) return <p>추천할 참석자가 없습니다. 참석자 칸에 직접 입력하거나 외부 참석자를 추가해 주세요.</p>;
  return (
    <div className="attendee-tree">
      {suggestions.map(({ attendee, count, lastDate, titleMatches }) => {
        const detail = [attendee.org !== directory?.organization ? attendee.org : "", `${count}회`, lastDate,
          titleMatches > 0 ? "회의명 일치" : ""].filter(Boolean).join(" · ");
        return (
          <label key={attendeeKey(attendee)} className="attendee-check">
            {/* astryx-allow: 기존 참석자 체크박스와 같은 행 모양을 쓴다 */}
            <input type="checkbox" checked={selected.has(attendeeKey(attendee))} onChange={() => toggle([attendee])} />
            <span><strong>{attendee.name}</strong>{detail ? <small>{detail}</small> : null}</span>
          </label>
        );
      })}
    </div>
  );
}

function RecentList({ directory, sessionId, selected, include }: {
  directory: Directory | null; sessionId: string | null; selected: Selection; include: (people: Attendee[], id: string) => void;
}) {
  const fetchRecent = useCallback((signal: AbortSignal) => loadRecentCombinations(directory, sessionId, signal), [directory, sessionId]);
  const { request, retry } = useRequest(fetchRecent, recentCombinationsFailure);
  if (request.kind === "loading") return <p role="status">최근 조합을 불러오는 중입니다.</p>;
  if (request.kind === "failed") {
    return <p role="alert">{request.error} <NoticeRetry onRetry={retry}>다시 불러오기</NoticeRetry></p>;
  }
  if (!request.value.length) return <p>불러올 최근 조합이 없습니다.</p>;
  return (
    <div className="attendee-recent">
      {request.value.map(({ id, title, date, people }) => {
        const included = people.every(person => selected.has(attendeeKey(person)));
        return (
          <button key={id} type="button" className="attendee-recent-row" disabled={included} onClick={() => include(people, id)}>
            <Clock3 aria-hidden="true" />
            <span>
              <strong>{title}</strong>
              <small>{date ? `${date} · ` : ""}내부 {people.length}명</small>
              <small>{people.map(person => person.name).join(", ")}</small>
            </span>
            <span className="attendee-recent-action">{included ? "추가됨" : "불러오기"}</span>
          </button>
        );
      })}
    </div>
  );
}

type Snapshot = { text: string; revision: string };
type Apply = (text: string, expected: Snapshot) => boolean;

function PickerDraft({ base, current, sessionId, title, disabled, apply, close }: {
  base: Snapshot; current: Snapshot; sessionId: string | null; title: string; disabled: boolean; apply: Apply; close: () => void;
}) {
  const { request, retry } = useRequest(loadAttendeeDirectory, attendeeDirectoryFailure);
  const directory = request.kind === "ready" ? request.value : null;
  const [view, setView] = useState<(typeof views)[number]["id"]>("organization");
  const [query, setQuery] = useState("");
  const [overrides, setOverrides] = useState<Map<string, Attendee | SuggestedAttendee | null>>(() => new Map());
  const [org, setOrg] = useState("");
  const [name, setName] = useState("");
  const [conflict, setConflict] = useState(false);

  const model = useMemo(() => editAttendees(base.text, directory), [base.text, directory]);
  const people = useMemo(() => directory ? directoryAttendees(directory) : [], [directory]);
  const groups = useMemo(() => {
    const departments = new Map<string, DirectoryPerson[]>();
    for (const person of people) {
      const members = departments.get(person.department) ?? [];
      members.push(person);
      departments.set(person.department, members);
    }
    return [...departments];
  }, [people]);
  const results = useMemo(() => {
    const needle = query.trim().normalize("NFC").toLowerCase();
    return people.filter(({ name, department, role }) => [name, department, role]
      .some(field => field?.toLowerCase().includes(needle)));
  }, [people, query]);

  const selected = new Map(model.original);
  for (const [key, person] of overrides) {
    if (person) selected.set(key, person);
    else selected.delete(key);
  }
  const next = overrides.size ? model.write(selected) : base.text;
  const stale = conflict || base.text !== current.text || base.revision !== current.revision;
  const check = usePrepCheck(next, disabled || stale || !!name);
  useLayoutEffect(() => {
    setOverrides(previous => new Map([...previous].filter(([, person]) => !person || !("source" in person))));
  }, [check.revision]);
  const limitExceeded = Array.from(next).length > PARTICIPANTS_LIMIT;
  const internalCount = [...selected.values()].filter(person => person.org === directory?.organization).length;
  const guest = { org: org.trim().normalize("NFC"), name: name.trim().normalize("NFC") };
  const duplicate = selected.has(attendeeKey(guest));
  const sameOrganization = guest.org === directory?.organization;
  const directoryKeys = useMemo(() => new Set(people.map(person => attendeeKey(person.attendee))), [people]);
  const hasUnlistedInternal = [...overrides.values()].some(person =>
    person !== null && person.org === directory?.organization && !directoryKeys.has(attendeeKey(person)));
  const invalidGuest = (org !== "" && !validAttendeeField(org, GUEST_FIELD_LIMIT))
    || (name !== "" && !validAttendeeField(name, GUEST_FIELD_LIMIT));
  const canAdd = request.kind !== "loading" && guest.org && guest.name && !invalidGuest && !duplicate && !sameOrganization;

  function change(attendees: Attendee[], value: boolean, source?: SuggestedAttendee["source"]) {
    if (source && !check.current()) return;
    setOverrides(previous => {
      const updated = new Map(previous);
      for (const person of attendees) {
        const key = attendeeKey(person);
        if (model.original.has(key) === value) updated.delete(key);
        else if (!value) updated.set(key, null);
        else if (!updated.get(key)) updated.set(key, source ? { ...person, source } : person);
      }
      return updated;
    });
  }

  function toggle(attendees: Attendee[], source?: SuggestedAttendee["source"]) {
    change(attendees, !attendees.every(person => selected.has(attendeeKey(person))), source);
  }

  function addGuest(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    event.stopPropagation();
    if (!canAdd) return;
    change([guest], true);
    setName("");
    event.currentTarget.querySelector<HTMLInputElement>("[name=guest-name]")?.focus();
  }

  function commitDraft() {
    if (apply(next, base)) close();
    else setConflict(true);
  }

  function applyDraft() {
    const choices = [...overrides.values()].filter((person): person is SuggestedAttendee => !!person && "source" in person);
    if (!choices.length) return commitDraft();
    void check.verifyAndApply(signal => attendeesStillVisible(choices, directory, sessionId, title, signal), commitDraft);
  }

  const guestHint = invalidGuest ? "소속과 이름에는 쉼표, 콜론, 줄바꿈을 넣을 수 없습니다."
    : sameOrganization ? "같은 소속의 참석자는 내부 명단에서 선택하거나 참석자 칸에 직접 입력해 주세요."
    : duplicate ? "이미 추가한 참석자입니다." : "";

  return (
    <div className="attendee-picker">
      <div className="attendee-views" role="group" aria-label="내부 참석자 찾기">
        {views.map(({ id, label, icon: Icon }) => (
          <button key={id} type="button" aria-pressed={id === view} onClick={() => setView(id)}>
            <Icon aria-hidden="true" />{label}
          </button>
        ))}
      </div>
      <div className="attendee-body">
        <section aria-label="내부 참석자" className="attendee-internal">
          <h3>{directory ? <>내부 참석자 <small>{directory.organization}</small></> : "참석자"}</h3>
          {(view === "organization" || view === "search") && request.kind === "loading" ? <p role="status">조직도를 불러오는 중입니다.</p>
            : (view === "organization" || view === "search") && request.kind === "failed" ? (
              <p role="alert">{request.error} <NoticeRetry onRetry={retry}>다시 불러오기</NoticeRetry></p>
            ) : null}
          {view === "organization" ? (directory && people.length > 0
            ? <div className="attendee-tree">
              {groups.map(([name, members], index) => <Department key={name} name={name} people={members}
                initiallyOpen={index === 0} {...{ selected, toggle }} />)}
            </div>
            : request.kind === "ready" ? <p>등록된 내부 참석자가 없습니다.</p> : null) : null}
          {view === "search" ? (directory && people.length > 0
            ? <>
              <Input type="search" aria-label="이름 또는 부서 검색" placeholder="이름 또는 부서 검색"
                value={query} onChange={event => setQuery(event.target.value)} />
              <div className="attendee-results">
                {results.length ? results.map(person => (
                  <PersonRow key={attendeeKey(person.attendee)} showDepartment {...{ person, selected, toggle }} />
                )) : <p>검색 결과가 없습니다.</p>}
              </div>
            </>
            : request.kind === "ready" ? <p>검색할 조직도가 없습니다.</p> : null) : null}
          {view === "recommended" && !check.signedOut ? <RecommendedList key={check.revision} {...{ directory, title, selected }}
            toggle={attendees => toggle(attendees, "recommended")} /> : null}
          {view === "recent" && !check.signedOut ? <RecentList key={check.revision} {...{ directory, sessionId, selected }}
            include={(attendees, id) => change(attendees, true, { id })} /> : null}
        </section>

        <section aria-label="외부 참석자" className="attendee-external">
          <h3>외부 참석자</h3>
          <form className="attendee-guest" onSubmit={addGuest}>
            <label>소속<Input aria-invalid={sameOrganization || undefined} autoComplete="off" maxLength={GUEST_FIELD_LIMIT}
              value={org} onChange={event => setOrg(event.target.value)} /></label>
            <label>이름<Input name="guest-name" autoComplete="off" maxLength={GUEST_FIELD_LIMIT}
              value={name} onChange={event => setName(event.target.value)} /></label>
            <Button type="submit" size="sm" disabled={!canAdd}><Plus aria-hidden="true" />외부 참석자 추가</Button>
            {guestHint ? <small role="status">{guestHint}</small> : null}
          </form>
        </section>
      </div>

      <div className="attendee-summary">
        {request.kind !== "loading" ? (
          <>
            <div className="attendee-count" aria-live="polite">
              <strong>{selected.size ? `선택한 참석자 ${selected.size}명` : "선택한 참석자 없음"}</strong>
              {selected.size ? <small>내부 {internalCount} · 외부 {selected.size - internalCount}</small> : null}
            </div>
            {selected.size ? (
              <div className="attendee-chips">
                {[...selected].map(([key, person]) => (
                  <button type="button" key={key} aria-label={`${person.org} ${person.name} 제외`} onClick={() => change([person], false)}>
                    {person.name}{person.org !== directory?.organization ? <small>{person.org}</small> : null}<X aria-hidden="true" />
                  </button>
                ))}
              </div>
            ) : null}
          </>
        ) : null}
        {check.checking ? <p role="status">추천을 확인하고 있습니다.</p>
          : check.error ? <p role="alert">{check.error} 명단 적용을 다시 눌러 주세요.</p>
          : stale ? <p role="alert">참석자 내용이 바뀌었습니다. 창을 닫고 다시 열어 주세요.</p>
          : hasUnlistedInternal ? <p role="alert">조직도에 없는 내부 참석자를 명단에서 빼 주세요. 참석자 칸에 직접 입력할 수 있습니다.</p>
          : limitExceeded ? <p role="alert">참석자 입력은 {PARTICIPANTS_LIMIT.toLocaleString("ko-KR")}자까지 가능합니다.</p>
          : guest.name ? <p role="status">입력 중인 외부 참석자를 추가하거나 이름을 지워 주세요.</p> : null}
        <div className="attendee-actions">
          <Button onClick={close}>취소</Button>
          <Button variant="primary" onClick={applyDraft}
            disabled={disabled || check.checking || request.kind === "loading" || stale || hasUnlistedInternal || limitExceeded || !!guest.name || next === base.text}>명단 적용</Button>
        </div>
      </div>
    </div>
  );
}

export function AttendeePicker({ text, revision, sessionId, title = "", disabled, apply }: Snapshot & {
  sessionId: string | null; title?: string; disabled: boolean; apply: Apply;
}) {
  const [base, setBase] = useState<Snapshot | null>(null);
  const close = () => setBase(null);
  return (
    <Dialog open={base !== null} onOpenChange={open => setBase(open ? { text, revision } : null)}
      title="참석자 선택" trigger={
        <Button size="sm" disabled={disabled}><Users aria-hidden="true" />참석자 선택</Button>
      } wide className="attendee-dialog">
      {base ? <PickerDraft {...{ base, current: { text, revision }, sessionId, title, disabled, apply, close }} /> : null}
    </Dialog>
  );
}
