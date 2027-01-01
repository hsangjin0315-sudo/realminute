import { getJSON, postJSON } from "../../lib/api.ts";

export interface Person {
  id: string;
  name: string;
}

export interface Member extends Person {
  meetings: number;
}

export interface ManagedProject {
  id: string;
  label: string;
  meetings: number;
  hidden: number;
  members: Member[];
}

export interface ManagedProjects {
  me: string;
  admin: boolean;
  projects: ManagedProject[];
  people: Person[] | null;
  creators: Person[] | null;
}

export const NAMELESS = "이름 없는 사용자";

export function ambiguousIds(people: Person[]): Set<string> {
  const counts = new Map<string, number>();
  for (const person of people) counts.set(person.name, (counts.get(person.name) ?? 0) + 1);
  return new Set(people.filter((p) => p.name === NAMELESS || (counts.get(p.name) ?? 0) > 1).map((p) => p.id));
}

export function removalWarning(member: Member, me: string, admin: boolean): string {
  const lines = [`이 사람이 만든 회의 ${member.meetings}건은 빠져 있는 동안 구성원이 함께 관리합니다. 다시 넣으면 다시 이 사람이 관리합니다.`];
  if (member.id === me && !admin) lines.push("빼고 나면 서버 관리자만 다시 넣을 수 있습니다.");
  return lines.join("\n");
}

export const loadManagedProjects = () => getJSON<ManagedProjects>("/api/meetings/projects/manage");

export const createProject = (label: string) => postJSON("/api/meetings/projects", { label });

export const setProjectMember = (projectId: string, user: string, member: boolean) =>
  postJSON("/api/meetings/projects/members", { project_id: projectId, user, member });

export const setProjectCreator = (user: string, creator: boolean) =>
  postJSON("/api/meetings/projects/creators", { user, creator });
