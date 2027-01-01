import { errMsg, getJSON } from "../../lib/api.ts";
import type { Session } from "../../types.ts";
import { attendeeKey, loadRecentCombinations, sessionAttendees, type Attendee, type Directory } from "./attendee-picker.ts";
import { PARTICIPANTS_PLANNED } from "./info-sync.ts";

export type TitleSuggestion = { title: string; count: number; lastDate: string };
export type AttendeeSuggestion = { attendee: Attendee; count: number; lastDate: string; titleMatches: number };
export type SuggestedAttendee = Attendee & { source: "recommended" | { id: string } };

export async function attendeesStillVisible(
  choices: SuggestedAttendee[], directory: Directory | null, sessionId: string | null, title: string, signal: AbortSignal,
): Promise<boolean> {
  const [ranked, recent] = await Promise.all([
    choices.some(person => person.source === "recommended") ? loadPrepSessions(signal) : [],
    choices.some(person => person.source !== "recommended") ? loadRecentCombinations(directory, sessionId, signal) : [],
  ]);
  const suggested = attendeeRecommendations(ranked, title, directory).map(row => attendeeKey(row.attendee));
  return choices.every(person => {
    const { source } = person;
    const key = attendeeKey(person);
    return source === "recommended" ? suggested.includes(key)
      : recent.some(row => row.id === source.id && row.people.some(member => attendeeKey(member) === key));
  });
}

export function prepRecommendationsFailure(err: unknown): string {
  return `추천을 불러오지 못했습니다: ${errMsg(err)}`;
}

export async function loadPrepSessions(signal: AbortSignal): Promise<Session[]> {
  const data = await getJSON<{ sessions?: unknown }>("/api/meetings/sessions?limit=200&sort=date_desc", signal);
  if (!data || !Array.isArray(data.sessions)) throw new Error("Invalid sessions response");
  return data.sessions.filter((row): row is Session =>
    Boolean(row && typeof row === "object" && typeof (row as Session).session_id === "string"));
}

function sessionDate(session: Session): string {
  return (session.meeting_date || session.created_at || "").slice(0, 10);
}

function usable(session: Session): boolean {
  return !session.metadata_damaged && session.status_bucket !== "deleted"
    && session.participants_status !== PARTICIPANTS_PLANNED && session.status === "completed";
}

function relevance(text: string, query: string): number {
  const needle = query.trim().normalize("NFC").toLowerCase();
  if (!needle) return 0;
  const haystack = text.normalize("NFC").toLowerCase();
  if (haystack.includes(needle)) return 2;
  const tokens = needle.split(/\s+/u).filter(token => token.length > 1);
  return tokens.filter(token => haystack.includes(token)).length >= 2 ? 1 : 0;
}

export function titleRecommendations(sessions: Session[], query: string, limit = 5): TitleSuggestion[] {
  const grouped = new Map<string, { title: string; count: number; lastDate: string; relevance: number }>();
  for (const session of sessions) {
    if (!usable(session)) continue;
    const title = (session.title || "").trim();
    if (!title) continue;
    const date = sessionDate(session);
    const key = title.normalize("NFC");
    const hit = relevance(title, query);
    if (query.trim() && !hit) continue;
    const current = grouped.get(key);
    if (current) {
      current.count += 1;
      if (date > current.lastDate) current.lastDate = date;
      if (hit > current.relevance) current.relevance = hit;
    } else grouped.set(key, { title, count: 1, lastDate: date, relevance: hit });
  }
  return [...grouped.values()]
    .sort((a, b) => b.relevance - a.relevance || b.count - a.count || b.lastDate.localeCompare(a.lastDate))
    .slice(0, limit)
    .map(({ title, count, lastDate }) => ({ title, count, lastDate }));
}

export function attendeeRecommendations(sessions: Session[], titleQuery: string, directory: Directory | null, limit = 8): AttendeeSuggestion[] {
  const grouped = new Map<string, AttendeeSuggestion>();
  for (const session of sessions) {
    if (!usable(session)) continue;
    const titleScore = relevance(session.title || "", titleQuery);
    const date = sessionDate(session);
    for (const attendee of sessionAttendees(session, directory)) {
      const key = attendeeKey(attendee);
      const current = grouped.get(key);
      if (current) {
        current.count += 1;
        current.titleMatches += titleScore;
        if (date > current.lastDate) current.lastDate = date;
      } else grouped.set(key, { attendee, count: 1, lastDate: date, titleMatches: titleScore });
    }
  }
  return [...grouped.values()]
    .sort((a, b) => b.titleMatches - a.titleMatches || b.count - a.count || b.lastDate.localeCompare(a.lastDate))
    .slice(0, limit);
}
