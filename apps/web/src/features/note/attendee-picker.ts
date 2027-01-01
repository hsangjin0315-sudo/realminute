import { errMsg, getJSON, q } from "../../lib/api.ts";
import type { Session } from "../../types.ts";
import { PARTICIPANTS_PLANNED } from "./info-sync.ts";

export const PARTICIPANTS_LIMIT = 2000;
export const GUEST_FIELD_LIMIT = 60;

export type Attendee = { org: string; name: string };
export type Directory = { organization: string; people: { department: string; name: string; role?: string }[] };

const invalidFieldChar = /[:：,、，\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/u;
const lineBreak = /(\r\n|[\r\n\x0b\x0c\x1c-\x1e\u0085\u2028\u2029])/u;

export function validAttendeeField(value: unknown, limit: number): value is string {
  return typeof value === "string" && Boolean(value.trim()) && !invalidFieldChar.test(value)
    && Array.from(value.trim()).length <= limit;
}

function isPerson(value: unknown): value is Directory["people"][number] {
  return Boolean(value && typeof value === "object"
    && "department" in value && validAttendeeField(value.department, 100)
    && "name" in value && validAttendeeField(value.name, 100)
    && (!("role" in value) || validAttendeeField(value.role, 100)));
}

export async function loadAttendeeDirectory(signal: AbortSignal): Promise<Directory | null> {
  const response = await getJSON<unknown>("/api/meetings/attendee-directory", signal);
  if (response && typeof response === "object" && "directory" in response) {
    const { directory } = response;
    if (directory === null) return null;
    if (directory && typeof directory === "object"
      && "organization" in directory && validAttendeeField(directory.organization, 100)
      && "people" in directory && Array.isArray(directory.people) && directory.people.every(isPerson)) {
      return { organization: directory.organization, people: directory.people };
    }
  }
  throw new Error("Invalid attendee directory response");
}

export const attendeeKey = ({ org, name }: Attendee): string => JSON.stringify([org, name.normalize("NFC")]);

export function attendeeDirectoryFailure(err: unknown): string {
  return `조직도를 불러오지 못했습니다: ${errMsg(err)}`;
}

export function recentCombinationsFailure(err: unknown): string {
  return `최근 조합을 불러오지 못했습니다: ${errMsg(err)}`;
}

export function directoryAttendees(directory: Directory) {
  return directory.people.map(person => {
    const attendee = { org: directory.organization, name: person.role ? `${person.name} ${person.role}` : person.name };
    return { ...person, attendee };
  });
}

function directoryNames(directory: Directory | null): Map<string, Attendee | null> {
  const names = new Map<string, Attendee | null>();
  if (!directory) return names;
  const people = directoryAttendees(directory);
  for (const { name, attendee } of people) {
    const alias = name.normalize("NFC");
    names.set(alias, names.has(alias) ? null : attendee);
  }
  for (const { attendee } of people) names.set(attendee.name.normalize("NFC"), attendee);
  return names;
}

type AttendeeLine = {
  line: string;
  end: string;
  org: string;
  prefix: string;
  names: { raw: string; name: string; separator: string }[];
};

function splitLines(text: string): AttendeeLine[] {
  const parts = text.split(lineBreak);
  return parts.flatMap<AttendeeLine>((line, i) => {
    if (i % 2) return [];
    const end = parts[i + 1] ?? "";
    const prefix = /^([^:：]+)[:：][\t ]*/u.exec(line);
    if (!prefix) return [{ line, end, org: "", prefix: "", names: [] }];
    const org = prefix[1].trim();
    const fields = line.slice(prefix[0].length).split(/([,、，])/u);
    const names = fields.flatMap((raw, j) => j % 2 ? [] : [{ raw, name: raw.trim(), separator: fields[j - 1] ?? "" }]);
    return [{ line, end, org, prefix: prefix[0], names }];
  });
}

export function editAttendees(text: string, directory: Directory | null) {
  const names = directoryNames(directory);
  function resolve(org: string, name: string): Attendee | null {
    if (!org || !name) return null;
    if (directory && org === directory.organization) return names.get(name.normalize("NFC")) ?? null;
    return validAttendeeField(org, PARTICIPANTS_LIMIT) && validAttendeeField(name, PARTICIPANTS_LIMIT)
      ? { org, name } : null;
  }

  const lines = splitLines(text);
  const original = new Map<string, Attendee>();
  for (const { org, names } of lines) {
    for (const { name } of names) {
      const person = resolve(org, name);
      if (person) original.set(attendeeKey(person), person);
    }
  }

  function write(selected: ReadonlyMap<string, Attendee>): string {
    const additions = new Map<string, string[]>();
    for (const [key, { org, name }] of selected) {
      if (original.has(key)) continue;
      const group = additions.get(org) ?? [];
      group.push(name);
      additions.set(org, group);
    }

    const lastLine = new Map<string, number>();
    lines.forEach(({ org, names }, i) => {
      if (names.at(-1)?.name) lastLine.set(org, i);
    });
    let result = lines.map(({ line, end, org, prefix, names }, i) => {
      const kept = names.filter(({ name }) => {
        const person = resolve(org, name);
        return !person || selected.has(attendeeKey(person));
      });
      const added = lastLine.get(org) === i ? additions.get(org) : undefined;
      if (added) additions.delete(org);
      if (kept.length !== names.length) {
        line = kept.some(({ name }) => name)
          ? prefix + kept.map(({ raw, separator }, j) => j ? separator + raw : raw.trimStart()).join("")
          : "";
      }
      if (added && !line) return `${prefix}${added.join(", ")}${end}`;
      if (added) {
        const content = line.trimEnd();
        line = `${content}, ${added.join(", ")}${line.slice(content.length)}`;
      }
      return line || kept.length === names.length ? line + end : "";
    }).join("");

    for (const [org, names] of additions) {
      if (result && !lineBreak.test(result.slice(-1))) result += "\n";
      result += `${org}: ${names.join(", ")}`;
    }
    return result;
  }

  return { original, write };
}

export function sessionAttendees(session: Session, directory: Directory | null): Attendee[] {
  const names = directoryNames(directory);
  const people = new Map<string, Attendee>();
  for (const group of session.index?.participants ?? []) {
    if (directory && group.org === directory.organization) {
      for (const name of group.names ?? []) {
        const person = names.get(name.normalize("NFC"));
        if (person) people.set(attendeeKey(person), person);
      }
    } else if (!directory && validAttendeeField(group.org, PARTICIPANTS_LIMIT)) {
      for (const name of group.names ?? []) {
        if (!validAttendeeField(name, PARTICIPANTS_LIMIT)) continue;
        const person = { org: group.org, name };
        people.set(attendeeKey(person), person);
      }
    }
  }
  return [...people.values()];
}

type RecentCombination = { id: string; title: string; date: string; people: Attendee[] };

export function recentCombination(session: Session, directory: Directory | null, currentId: string | null, today: string): RecentCombination | null {
  const date = (session.meeting_date || session.created_at || "").slice(0, 10);
  if (session.session_id === currentId || session.metadata_damaged || session.participants_status === PARTICIPANTS_PLANNED
    || (session.status !== "completed" && session.status_bucket !== "done") || date > today) return null;
  const people = sessionAttendees(session, directory);
  return people.length ? { id: session.session_id, title: session.title || "제목 없는 회의", date, people } : null;
}

export async function loadRecentCombinations(directory: Directory | null, currentId: string | null, signal: AbortSignal) {
  const date = new Date();
  const today = new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 10);
  const combinations: RecentCombination[] = [];
  const seen = new Set<string>();
  const limit = 30;
  for (let offset = 0; offset < 3 * limit && combinations.length < 5; offset += limit) {
    const params = q({ ...(directory ? { participant: directory.organization } : {}), sort: "date_desc", limit, offset });
    const page = await getJSON<{ sessions: Session[]; has_more: boolean }>(`/api/meetings/sessions?${params}`, signal);
    for (const session of page.sessions) {
      const match = recentCombination(session, directory, currentId, today);
      if (!match) continue;
      const combination = JSON.stringify(match.people.map(attendeeKey).sort());
      if (seen.has(combination)) continue;
      seen.add(combination);
      combinations.push(match);
      if (combinations.length === 5) break;
    }
    if (!page.has_more) break;
  }
  return combinations;
}
