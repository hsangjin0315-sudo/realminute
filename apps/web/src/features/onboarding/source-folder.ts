import { deleteJSON, errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { createStore } from "../../lib/store.ts";
import { loadAuthorChoices } from "../note/options.ts";

const URL = "/api/source-folder";

export type FolderState = "off" | "reading" | "paused" | "indexing" | "downloading" | "ready" | "missing_model" | "failed" | "unreachable";

export interface SourceFolder {
  supported: boolean;
  reason?: string;
  folder?: string;
  semantic?: boolean;
  state?: FolderState;
  documents?: number;
  unread?: number;
  partial?: boolean;
  converter?: boolean;
  done?: number;
  total?: number;
}

export const sourceStore = createStore<{ source: SourceFolder | null; draft: string; busy: boolean; error: string }>({
  source: null, draft: "", busy: false, error: "",
});
const get = sourceStore.get;
const set = sourceStore.set;

export const isMoving = (source: SourceFolder | null): boolean =>
  !!source?.folder && ["reading", "paused", "indexing"].includes(source.state ?? "");

export function folderStatus(source: SourceFolder): string {
  switch (source.state) {
    case "reading": return "문서를 읽고 있습니다.";
    case "paused": return "녹음이나 작성이 끝나면 자료 검색 준비를 이어갑니다.";
    case "indexing": return `뜻 검색을 준비하고 있습니다(${source.done ?? 0}/${source.total ?? 0}). 그동안에는 단어로 찾습니다.`;
    case "downloading": return `뜻 검색 모델을 받고 있습니다(${source.total ? Math.floor((source.done ?? 0) / source.total * 100) : 0}%). 그동안에는 단어로 찾습니다.`;
    case "missing_model": return "뜻 검색에 필요한 파일이 이 PC에 없어 단어로 찾습니다. 모델 파일을 직접 넣을 수 있습니다.";
    case "failed": return "뜻 검색을 켜지 못해 단어로 찾습니다. 모델 파일을 다시 넣거나 잠시 뒤 다시 해 보세요.";
    case "unreachable": return "연결한 폴더를 열 수 없습니다. 폴더가 있는지 확인하거나, 연결을 끊고 다시 고르세요.";
    default: return source.semantic ? "단어와 뜻으로 찾습니다." : "단어로 찾습니다.";
  }
}

export function unreadNotice({ unread = 0, partial, converter }: SourceFolder): string {
  const lines: string[] = [];
  if (unread > 0) {
    lines.push(converter
      ? `문서 ${unread}개는 읽지 못해 검색에서 빠집니다. 글자가 없는 스캔 문서나 암호가 걸린 문서인지 확인하세요.`
      : `문서 ${unread}개는 읽지 못해 검색에서 빠집니다. 이 기기에 문서 변환 도구가 없어 HWP·HWPX는 읽지 못합니다. MD 문서는 찾습니다.`);
  }
  if (partial) lines.push("열지 못한 하위 폴더가 있습니다. 폴더 권한을 확인하세요.");
  return lines.join(" ");
}

export async function loadSourceFolder(): Promise<void> {
  const before = get().source;
  if (get().busy) return;
  try {
    const source = await getJSON<SourceFolder>(URL);
    if (!get().busy && get().source === before) set({ source, error: "" });
  } catch (err) {
    if (!get().busy && get().source === before) set({ error: errMsg(err) });
  }
}

export const setSourceDraft = (draft: string): void => set({ draft });

async function change(run: () => Promise<SourceFolder | null>): Promise<void> {
  if (get().busy) return;
  set({ busy: true, error: "" });
  try {
    const source = await run();
    if (source) {
      set({ source, draft: "" });
      void loadAuthorChoices();
    }
  } catch (err) {
    set({ error: errMsg(err) });
  } finally {
    set({ busy: false });
  }
}

export const connectFolder = (dir: string): Promise<void> => change(() => postJSON<SourceFolder>(URL, { dir }));

export const setSemantic = (semantic: boolean): Promise<void> => change(() => postJSON<SourceFolder>(URL, { semantic }));

export const importModelFile = (file: string): Promise<void> => change(() => postJSON<SourceFolder>(URL, { model: file }));

export const pickModelFile = (): Promise<void> => change(async () => {
  const picked = await window.realminuteDesktop?.chooseModelFile?.();
  if (picked && !picked.ok) set({ error: picked.error ?? "모델 파일을 고르지 못했습니다." });
  return picked?.file ? postJSON<SourceFolder>(URL, { model: picked.file }) : null;
});

export const pickFolder = (): Promise<void> => change(async () => {
  const picked = await window.realminuteDesktop?.chooseSourceDir?.();
  if (picked && !picked.ok) set({ error: picked.error ?? "자료 폴더를 고르지 못했습니다." });
  return picked?.dir ? postJSON<SourceFolder>(URL, { dir: picked.dir, semantic: get().source?.semantic ?? true }) : null;
});

export const disconnectFolder = (): Promise<void> => change(async () => {
  const agreed = await askConfirm({
    title: "자료 폴더 연결을 끊을까요?",
    description: "검색 색인과 한글 문서 변환본을 지우고 회의록 작성에서 폴더 사용을 중단합니다. 원본은 그대로 둡니다.",
    confirmLabel: "연결 끊기",
    danger: true,
  });
  return agreed ? deleteJSON<SourceFolder>(URL, {}, "자료 폴더 연결을 끊지 못했습니다") : null;
});

export function resetSourceFolderForTest(): void {
  set({ source: null, draft: "", busy: false, error: "" });
}
