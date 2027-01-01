import { ApiError, deleteJSON, errMsg, getJSON, patchJSON, postJSON } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { createStore } from "../../lib/store.ts";
import { offerFeature } from "../../lib/config.ts";
import { loadAuthorChoices } from "../note/options.ts";
import { toast } from "../../lib/toast.ts";

const STATE_URL = "/api/onboarding";
const KEYS_URL = "/api/ai-keys";
const AUTHORING_URL = "/api/authoring";
const TOOLS_URL = "/api/ai-tools";
const DATABASE_URL = "/api/database";
const DATABASE_TEST_URL = "/api/database/test";
const WIKI_URL = "/api/wiki-folder";
export const LOCAL_AI = "local-llm";

export const SENDS_AUDIO_NOTE = "Google 전사 켜짐 · 전사할 때 녹음 음성이 Google로 전송됩니다";
const SENT_TEXT = "AI 작성 켜짐 · 회의 이름·날짜·시간·성격·장소·참석자·안건·녹취록·메모·첨부 파일에서 읽은 글·조직 이름이";
export const SENDS_TEXT_NOTE = `${SENT_TEXT} Google로 전송됩니다`;
const TOOL_WRITERS: Record<string, { name: string; vendor: string; terms: string }> = {
  claude: {
    name: "Claude Code",
    vendor: "Anthropic",
    terms: "이 PC에서 Claude Code에 로그인한 계정의 사용량과 요금을 씁니다. 한도를 넘으면 추가 요금이 나올 수 있으니 계정 설정을 확인하세요. "
      + "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 Anthropic으로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. "
      + "계정의 학습 사용 설정에 따라 내용이 학습에 쓰이고 오래 보관될 수 있습니다. 먼저 확인하세요. ",
  },
  codex: {
    name: "Codex",
    vendor: "OpenAI",
    terms: "이 PC에서 Codex에 로그인한 ChatGPT 구독 계정의 사용량을 씁니다. 크레딧 설정에 따라 추가 요금이 나올 수 있으니 확인하세요. "
      + "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 OpenAI로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. "
      + "ChatGPT 데이터 설정에 따라 내용이 학습에 쓰일 수 있습니다. 먼저 확인하세요. ",
  },
  opencode: {
    name: "opencode",
    vendor: "OpenCode",
    terms: "이 PC의 opencode에 로그인한 OpenCode Go 구독의 사용량을 씁니다. 잔액 사용을 켜 두었으면 한도를 넘을 때 요금이 더 나옵니다. "
      + "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 OpenCode(opencode.ai)를 거쳐 GLM-5.4 모델 운영 업체로 전송됩니다. "
      + "휴대폰에서 올린 녹음의 글도 포함됩니다. 보관과 학습 사용 조건은 OpenCode Go 안내에서 먼저 확인하세요. ",
  },
};
const SENDS_TEXT_NOTES: Record<string, string> = {
  gemini: SENDS_TEXT_NOTE,
  ...Object.fromEntries(Object.entries(TOOL_WRITERS).map(([id, tool]) => [id, `${SENT_TEXT} ${tool.vendor}로 전송됩니다`])),
};

export const toolWriter = (provider: string | undefined) =>
  provider && Object.hasOwn(TOOL_WRITERS, provider) ? TOOL_WRITERS[provider] : null;
export const SENDS_DB_NOTE = "사업·과제나 회의 이름으로 찾은 데이터베이스 발췌(최대 4건, 각 500자)가 함께 전송됩니다";
const UNSAVED_KEY_NOTE = "API 키를 저장하지 않아 전사는 이 PC에서 합니다.";
const UNSAVED_AI_NOTE = "API 키를 저장하지 않아 AI 작성은 켜지지 않았습니다.";

type DatabaseUse = Pick<FirstRun, "sendsText" | "dbConnected"> & { dbSendTo?: string };

export const sendsDatabase = ({ sendsText, dbConnected, dbSendTo = sendsText }: DatabaseUse) =>
  !!sendsText && dbConnected && dbSendTo === sendsText;

export const productName = ({ saved, sendsText }: Pick<FirstRun, "saved" | "sendsText">) =>
  saved ? `RealMinute · AI 작성${sendsText || saved.authoring_consent?.provider === LOCAL_AI ? "" : " 꺼짐"}` : "";

export const outboundNote = (run: DatabaseUse & Pick<FirstRun, "sendsAudio">) =>
  [
    run.sendsAudio ? SENDS_AUDIO_NOTE : "",
    SENDS_TEXT_NOTES[run.sendsText] ?? "",
    sendsDatabase(run) ? SENDS_DB_NOTE : "",
  ].filter(Boolean).map((sentence) => `${sentence}.`).join(" ");

export const STEP_TITLES = {
  setup: "기본 설정",
  ai: "AI 고르기",
  phone: "다른 기기 접속",
} as const;
export type StepId = keyof typeof STEP_TITLES;

export const stepsFor = (canConnect: boolean) =>
  (Object.keys(STEP_TITLES) as StepId[]).filter((id) => id !== "phone" || canConnect);

const LEGACY_STEP_INDEX = [0, 0, 1, 2, 2, 2];

function isLegacy(saved: Onboarding): boolean {
  if (saved.step_layout === "three") return false;
  return saved.onboarding_version === 1 || saved.skipped_steps.some(id => id === "storage" || id === "profile" || id === "data");
}

function normalizedSkipped(saved: Onboarding | null): StepId[] {
  if (!saved) return [];
  const legacy = isLegacy(saved);
  const items = saved.skipped_steps.map(id => legacy && id === "profile" ? "setup" : id);
  return [...new Set(items.filter((id): id is StepId => Object.hasOwn(STEP_TITLES, id)))];
}

export interface Onboarding {
  onboarding_version?: 1;
  step_layout?: "three";
  step: number;
  completed_at: string | null;
  skipped_steps: string[];
  display_name: string;
  org_name: string;
  ai: { transcription: { mode: "local" | "api" } };
  authoring_consent: { provider: string; auto: boolean } | null;
  connected_writers?: Record<string, string>;
}

export function connectedWriters(saved: Pick<Onboarding, "authoring_consent" | "connected_writers"> | null): string[] {
  const first = saved?.authoring_consent?.provider;
  return [...new Set([...(first ? [first] : []), ...Object.keys(saved?.connected_writers ?? {})])];
}

export const writerLabel = (provider: string): string =>
  provider === LOCAL_AI ? "로컬(보안)" : toolWriter(provider)?.name ?? "Gemini";

export function alsoSendsNote(saved: Onboarding | null, sendsText: string): string {
  const others = connectedWriters(saved).filter((provider) => provider !== LOCAL_AI && provider !== sendsText);
  return others.length
    ? `작성 목록에서 ${others.map(writerLabel).join(", ")}(으)로 바꿔 고르면 회의 글이 그곳으로 전송됩니다.`
    : "";
}

export interface Storage { dir: string; free_bytes: number; can_change: boolean }
export interface KeyStatus { supported: boolean; reason: string; stored: boolean }
export interface DatabaseStatus {
  supported: boolean;
  reason: string;
  stored: boolean;
  host: string;
  port: number;
  dbname: string;
  user: string;
  send_to: string;
}
export interface DatabaseInput {
  host: string;
  port: string;
  dbname: string;
  user: string;
  password: string;
}
export interface AiTool { id: string; name: string; installed: boolean; ready: boolean; reason: string; warning: string }
interface Answer {
  onboarding: Onboarding;
  has_meetings: boolean;
  storage: Storage;
  sends_audio: boolean;
  sends_text: string;
  db_connected?: boolean;
  db_send_to?: string;
  local_ai?: LocalAi | null;
}

export interface LocalAi { url: string; model: string }

declare global {
  interface Window {
    realminuteDesktop?: {
      chooseDataDir(): Promise<{ ok: boolean; changed?: boolean; error?: string }>;
      restart?(): Promise<{ ok: boolean }>;
      chooseWikiDir?(): Promise<{ ok: boolean; dir?: string; error?: string }>;
      chooseSourceDir?(): Promise<{ ok: boolean; dir?: string; error?: string }>;
      chooseModelFile?(): Promise<{ ok: boolean; file?: string; error?: string }>;
      systemAudio?: { supported: boolean; mac: boolean };
      onReleaseCapture?(callback: () => void): () => void;
    };
  }
}

type WikiFolderStatus = { dir: string; connected?: boolean };

export interface FirstRun {
  open: boolean;
  steps: StepId[];
  index: number;
  resume: boolean;
  saved: Onboarding | null;
  storage: Storage | null;
  keys: KeyStatus | null;
  sendsAudio: boolean;
  wantsApi: boolean;
  sendsText: string;
  wantsAi: boolean;
  wantsLocalAi: boolean;
  localAi: LocalAi | null;
  wikiDir: string;
  wikiConnected: boolean;
  wikiDraft: string | null;
  localAiDraft: LocalAi | null;
  tools: AiTool[] | null;
  db: DatabaseStatus | null;
  dbConnected: boolean;
  dbSendTo: string;
  dbDirty: boolean;
  dbTestMessage: string;
  dbTestOk: boolean | null;
  displayName: string;
  orgName: string;
  busy: boolean;
  error: string;
  corrupt: { recoverable: boolean } | null;
}

const closed: FirstRun = {
  open: false, steps: stepsFor(false), index: 0, resume: false, saved: null, storage: null, keys: null,
  sendsAudio: false, wantsApi: false, sendsText: "", wantsAi: false, wantsLocalAi: false, localAi: null, localAiDraft: null, tools: null,
  wikiDir: "", wikiConnected: false, wikiDraft: null,
  db: null, dbConnected: false, dbSendTo: "", dbDirty: false, dbTestMessage: "", dbTestOk: null,
  displayName: "", orgName: "", busy: false, error: "", corrupt: null,
};

export function resumeIndex({ saved, steps }: Pick<FirstRun, "saved" | "steps">): number {
  if (!saved) return 0;
  const index = isLegacy(saved)
    ? LEGACY_STEP_INDEX[Math.min(saved.step, LEGACY_STEP_INDEX.length - 1)] ?? 0
    : saved.step;
  return Math.max(0, Math.min(index, steps.length - 1));
}

export const firstRunStore = createStore<FirstRun>({ ...closed });
const get = firstRunStore.get;
const set = firstRunStore.set;
let accountGeneration = 0;
let wikiLoadGeneration = 0;
let dbLoadGeneration = 0;
let dbInputGeneration = 0;
let dbTestGeneration = 0;

function adopt({ onboarding, storage, sends_audio, sends_text, db_connected, db_send_to, local_ai }: Answer): void {
  set({
    localAi: local_ai ?? null,
    saved: onboarding,
    storage,
    sendsAudio: sends_audio,
    sendsText: sends_text,
    dbConnected: db_connected ?? get().dbConnected,
    dbSendTo: db_send_to ?? get().dbSendTo,
    corrupt: null,
  });
}

function show(answer: Answer): void {
  adopt(answer);
  const { onboarding } = answer;
  const started = !onboarding.completed_at && (onboarding.step > 0 || onboarding.skipped_steps.length > 0);
  set({
    open: true, resume: started, index: 0, error: "", wantsApi: false, wantsAi: false, wantsLocalAi: false,
    localAiDraft: null, displayName: onboarding.display_name, orgName: onboarding.org_name,
  });
}

async function load(auto: boolean, target?: StepId): Promise<void> {
  try {
    const answer = await getJSON<Answer>(STATE_URL);
    if (auto && (answer.onboarding.completed_at || answer.has_meetings)) adopt(answer);
    else {
      show(answer);
      if (target) set({ resume: false, index: get().steps.indexOf(target), error: "" });
    }
  } catch (err) {
    const data = err instanceof ApiError ? err.data : {};
    const corrupt = typeof data.recoverable === "boolean" ? { recoverable: data.recoverable } : null;
    if (auto && data.has_meetings !== false) return;
    set({ open: true, resume: false, corrupt, error: errMsg(err) });
  }
}

export function loadFirstRun(canConnect: boolean): Promise<void> {
  set({ steps: stepsFor(canConnect) });
  return load(true);
}

export function openFirstRun(target?: StepId): Promise<void> {
  return load(false, target);
}

const apiUnsaved = () => get().wantsApi && get().saved?.ai.transcription.mode !== "api";

const aiUnsaved = () => get().wantsAi && !get().saved?.authoring_consent;

export const DEFAULT_LOCAL_AI_URL = "http://127.0.0.1:11434";

type Draft = "profile" | "wiki" | "localAi";

const DRAFT_NAMES: Record<Draft, string> = { profile: "이름과 조직", wiki: "위키 폴더", localAi: "로컬 AI 연결" };

function unsavedDrafts(): Draft[] {
  const { saved, displayName, orgName, wikiDir, wikiDraft, localAi, localAiDraft } = get();
  const dirty: Record<Draft, boolean> = {
    profile: !!saved && (displayName.trim() !== saved.display_name || orgName.trim() !== saved.org_name),
    wiki: wikiDraft !== null && wikiDraft.trim() !== wikiDir,
    localAi: localAiDraft !== null && (localAiDraft.url.trim() !== (localAi?.url ?? DEFAULT_LOCAL_AI_URL)
      || localAiDraft.model.trim() !== (localAi?.model ?? "")),
  };
  return (Object.keys(dirty) as Draft[]).filter((draft) => dirty[draft]);
}

async function mayDrop(drafts: Draft[]): Promise<boolean> {
  if (!drafts.length) return true;
  const leave = await askConfirm({
    title: "저장하지 않은 입력이 있습니다",
    description: `넘어가면 입력한 ${drafts.map((draft) => DRAFT_NAMES[draft]).join(", ")} 내용은 저장되지 않습니다.`,
    confirmLabel: "저장하지 않고 넘어가기",
  });
  if (!leave) return false;
  if (drafts.includes("profile")) set({ displayName: get().saved?.display_name ?? "", orgName: get().saved?.org_name ?? "" });
  if (drafts.includes("wiki")) set({ wikiDraft: null });
  if (drafts.includes("localAi")) set({ localAiDraft: null });
  return true;
}

async function mayLeaveApiChoice(): Promise<boolean> {
  if (aiUnsaved()) {
    const leave = await askConfirm({
      title: "API 키를 저장하지 않았습니다",
      description: "넘어가면 AI 작성은 켜지지 않고, 녹음은 전사만 합니다.",
      confirmLabel: "AI 없이 넘어가기",
    });
    if (!leave) return false;
    set({ wantsAi: false });
  }
  if (!apiUnsaved()) return true;
  const ok = await askConfirm({
    title: "API 키를 저장하지 않았습니다",
    description: "넘어가면 Google 전사는 켜지지 않고, 전사는 이 PC에서 합니다.",
    confirmLabel: "이 PC 전사로 넘어가기",
  });
  if (ok) set({ wantsApi: false });
  return ok;
}

export function closeFirstRun(): void {
  if (apiUnsaved()) toast(UNSAVED_KEY_NOTE, "warn");
  if (aiUnsaved()) toast(UNSAVED_AI_NOTE, "warn");
  const drafts = unsavedDrafts();
  if (drafts.length) toast(`저장하지 않은 입력은 버렸습니다: ${drafts.map((draft) => DRAFT_NAMES[draft]).join(", ")}`, "warn");
  set({ open: false, wikiDraft: null, localAiDraft: null, wantsApi: false, wantsAi: false, wantsLocalAi: false });
}

export function setWikiDraft(wikiDraft: string): void {
  set({ wikiDraft });
}

export function setLocalAiDraft(localAiDraft: LocalAi): void {
  set({ localAiDraft });
}

export function setProfileDraft(draft: Partial<Pick<FirstRun, "displayName" | "orgName">>): void {
  set(draft);
}

async function act(run: () => Promise<void>): Promise<void> {
  if (get().busy) return;
  const account = accountGeneration;
  set({ busy: true, error: "" });
  try {
    await run();
  } catch (err) {
    if (account === accountGeneration) set({ error: errMsg(err) });
  } finally {
    if (account === accountGeneration) set({ busy: false });
  }
}

async function save(patch: Record<string, unknown>): Promise<void> {
  adopt(await postJSON<Answer>(STATE_URL, "step" in patch ? { ...patch, step_layout: "three" } : patch));
}

export async function enterStep(): Promise<void> {
  const { steps, index, resume } = get();
  if (resume) return;
  if (steps[index] !== "ai") return;
  try {
    set({ keys: await getJSON<KeyStatus>(KEYS_URL) });
    await refreshTools();
  } catch (err) {
    set({ error: errMsg(err) });
  }
}

export async function loadWikiDir(): Promise<void> {
  const generation = ++wikiLoadGeneration;
  try {
    const { dir, connected } = await getJSON<WikiFolderStatus>(WIKI_URL);
    if (generation === wikiLoadGeneration) set({ wikiDir: dir ?? "", wikiConnected: !!dir && connected === true });
  } catch (err) {
    if (generation === wikiLoadGeneration) set({ wikiConnected: false, error: errMsg(err) });
  }
}

export async function loadDatabaseStatus(): Promise<void> {
  const generation = ++dbLoadGeneration;
  set(({ db, dbDirty }) => ({ db: dbDirty && !db?.stored ? db : null, error: "" }));
  clearDatabaseTest();
  try {
    const db = await getJSON<DatabaseStatus>(DATABASE_URL);
    if (generation === dbLoadGeneration) set({ db, dbConnected: db.stored, dbSendTo: db.send_to });
  } catch (err) {
    if (generation === dbLoadGeneration) set({ error: errMsg(err) });
  }
}

export async function refreshTools(): Promise<void> {
  set({ tools: null });
  try {
    set({ tools: (await getJSON<{ tools: AiTool[] }>(TOOLS_URL)).tools });
  } catch (err) {
    set({ tools: [], error: errMsg(err) });
  }
}

export function resumeFirstRun(): void {
  set({ resume: false, index: resumeIndex(get()) });
}

export function restartFirstRun(): Promise<void> {
  return act(async () => {
    await save({ step: 0, skipped_steps: [] });
    set({ resume: false, index: 0 });
  });
}

function advance(skip: boolean): Promise<void> {
  return act(async () => {
    if (!await mayLeaveApiChoice()) return;
    const id = get().steps[get().index];
    const leaving: Partial<Record<StepId, Draft[]>> = { ai: ["localAi"], ...(skip ? { setup: ["profile", "wiki"] } : { setup: ["wiki"] }) };
    if (!await mayDrop(unsavedDrafts().filter((draft) => leaving[id]?.includes(draft)))) return;
    const { steps, index, saved, displayName, orgName } = get();
    const skipped = normalizedSkipped(saved).filter((item) => item !== id);
    const last = index === steps.length - 1;
    await save({
      step: Math.min(index + 1, steps.length),
      skipped_steps: skip ? [...skipped, id] : skipped,
      ...(!skip && id === "setup" ? { display_name: displayName, org_name: orgName } : {}),
      ...(last ? { complete: true } : {}),
    });
    if (last) set({ open: false });
    else set({ index: index + 1 });
  });
}

export const nextStep = () => advance(false);
export const skipStep = () => advance(true);

export function goToStep(id: StepId): void {
  set({ index: get().steps.indexOf(id), error: "" });
}

export function backStep(): void {
  set({ index: Math.max(0, get().index - 1), error: "" });
}

export function skipAll(): Promise<void> {
  return act(async () => {
    if (!await mayLeaveApiChoice() || !await mayDrop(unsavedDrafts())) return;
    const { steps, index, saved, resume } = get();
    const skipped = new Set([...normalizedSkipped(saved), ...steps.slice(resume ? resumeIndex(get()) : index)]);
    await save({ step: steps.length, skipped_steps: [...skipped], complete: true });
    set({ open: false });
  });
}

export function recoverCorrupt(): Promise<void> {
  return act(async () => {
    const ok = await askConfirm({
      title: "첫 설정을 새로 시작할까요?",
      description: "읽지 못한 설정 파일은 백업으로 남깁니다. 저장한 데이터베이스 연결은 지웁니다. 회의와 음성은 바뀌지 않습니다.",
      confirmLabel: "백업하고 새로 시작",
    });
    if (!ok) return;
    show(await postJSON<Answer>(STATE_URL, { reset_corrupt: true }));
  });
}

const sendToGoogle = () => askConfirm({
  title: "음성을 Google로 보낼까요?",
  description: "API 전사를 쓰면 전사할 때 녹음 음성과 회의에서 익힌 용어가 Google 서버로 전송됩니다. Google 요금이 나올 수 있습니다. "
    + "결제를 연결하지 않은 무료 키는 Google이 보낸 내용을 제품 개선에 쓰고 사람이 읽을 수 있습니다. 회의처럼 기밀·개인정보가 있으면 무료 키를 쓰지 마세요.",
  confirmLabel: "Google 전사 사용",
});

const sendTextToGoogle = () => askConfirm({
  title: "회의 글을 Google로 보낼까요?",
  description: "회의록을 쓸 때 회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 Google 서버로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. "
    + "결제를 연결하지 않은 무료 키는 Google이 보낸 내용과 결과를 제품 개선에 쓰고 사람이 읽을 수 있습니다. 회의 내용처럼 기밀·개인정보가 있으면 무료 키를 쓰지 마세요. "
    + "결제를 연결한 키는 제품 개선에 쓰지 않지만, 정책 위반 확인을 위해 한동안 기록이 남고 요금이 나옵니다. "
    + "Google 약관상 18세 이상이 업무용으로만 쓸 수 있고, 유럽경제지역·스위스·영국에서는 결제를 연결한 키만 써야 합니다. "
    + "작성을 취소해도 이미 보낸 내용은 전송된 상태입니다. 참석자에게 알리고 동의를 받을 책임은 사용자에게 있습니다.",
  confirmLabel: "AI 작성 사용",
});

const saveAiWriting = async (provider: string, auto: boolean) =>
  adopt(await postJSON<Answer>(AUTHORING_URL, { provider, consent: true, auto }));

export function chooseToolWriting(provider: string): Promise<void> {
  const tool = toolWriter(provider);
  if (!tool) return Promise.resolve();
  const warning = get().tools?.find((found) => found.id === provider)?.warning;
  set({ wantsAi: false });
  return act(async () => {
    const agreed = await askConfirm({
      title: `${tool.name}로 회의록을 쓸까요?`,
      description: (warning ? `${warning} ` : "") + tool.terms
        + "제공자 정책이 바뀌면 이 연결이 중단되거나 허용되지 않을 수 있습니다. 계정 공유는 하지 마세요. "
        + "작성을 취소해도 이미 보낸 내용은 전송된 상태입니다. 참석자에게 알리고 동의를 받을 책임은 사용자에게 있습니다.",
      confirmLabel: `${tool.name} 사용`,
    });
    if (!agreed) return;
    await saveAiWriting(provider, false);
    set({ localAiDraft: null });
  });
}

export const needsKeyInput = ({ keys, saved, wantsApi, wantsAi }: FirstRun) =>
  !!keys?.supported && !keys.stored
  && (wantsApi || wantsAi || saved?.ai.transcription.mode === "api" || saved?.authoring_consent?.provider === "gemini");

export function chooseLocalAi(): void {
  set({ wantsAi: false, wantsLocalAi: true });
}

export function saveLocalAi(url: string, model: string): Promise<void> {
  return act(async () => {
    adopt(await postJSON<Answer>(AUTHORING_URL, { provider: LOCAL_AI, url, model, consent: true, auto: false }));
    set({ wantsLocalAi: false, localAiDraft: null });
  });
}

async function keepWikiDir(dir: string, onSaved?: () => void): Promise<void> {
  const account = accountGeneration;
  const { dir: saved, connected = true } = await postJSON<WikiFolderStatus>(WIKI_URL, { dir });
  if (account !== accountGeneration) return;
  wikiLoadGeneration++;
  offerFeature("wiki-menu", !!saved);
  set({ wikiDir: saved, wikiConnected: !!saved && connected === true });
  if (onSaved) onSaved();
  else if (get().wikiDraft === dir) set({ wikiDraft: null });
}

export function saveWikiDir(dir: string, onSaved?: () => void): Promise<void> {
  return act(() => keepWikiDir(dir, onSaved));
}

export function pickWikiDir(onSaved?: () => void): Promise<void> {
  return act(async () => {
    const account = accountGeneration;
    const result = await window.realminuteDesktop?.chooseWikiDir?.();
    if (account !== accountGeneration) return;
    if (result && !result.ok) set({ error: result.error ?? "위키 폴더를 고르지 못했습니다." });
    else if (result?.dir) await keepWikiDir(result.dir, onSaved);
  });
}

export function chooseAiWriting(): Promise<void> {
  set({ wantsLocalAi: false, localAiDraft: null });
  if (get().saved?.authoring_consent?.provider === "gemini") return Promise.resolve();
  set({ wantsAi: true });
  if (!get().keys?.stored) return Promise.resolve();
  return act(async () => {
    if (await sendTextToGoogle()) await saveAiWriting("gemini", false);
    set({ wantsAi: false });
  });
}

export function chooseLocalWriting(): Promise<void> {
  return act(async () => {
    if (get().dbConnected) {
      const ok = await askConfirm({
        title: "AI 작성을 끌까요?",
        description: "AI 작성을 끄면 저장한 데이터베이스 연결도 지웁니다.",
        confirmLabel: "바꾸고 연결 지우기",
        danger: true,
      });
      if (!ok) return;
    }
    dbLoadGeneration++;
    set({ wantsAi: false, wantsLocalAi: false, localAiDraft: null, db: null });
    adopt(await postJSON<Answer>(AUTHORING_URL, { provider: "extractive" }));
  });
}

export function disconnectWriter(provider: string): Promise<void> {
  return act(async () => {
    adopt(await postJSON<Answer>(AUTHORING_URL, { provider, disconnect: true }));
  });
}

export function setAutoWriting(auto: boolean): Promise<void> {
  const provider = get().saved?.authoring_consent?.provider;
  return provider ? act(async () => {
    try {
      adopt(await patchJSON<Answer>(AUTHORING_URL, { provider, consent: true, auto }));
    } catch (err) {
      adopt(await getJSON<Answer>(STATE_URL));
      throw err;
    }
  }) : Promise.resolve();
}

const saveApiMode = () => save({ ai: { transcription: { mode: "api", provider: "gemini", model: "" } } });

export function chooseApiTranscription(): Promise<void> {
  set({ wantsApi: true });
  return get().keys?.stored ? chooseStoredKey() : Promise.resolve();
}

export function chooseLocalTranscription(): Promise<void> {
  set({ wantsApi: false });
  return act(() => save({ ai: { transcription: { mode: "local", provider: "whisper", model: "ggml-base.bin" } } }));
}

function chooseStoredKey(): Promise<void> {
  return act(async () => {
    if (await sendToGoogle()) await saveApiMode();
    set({ wantsApi: false });
  });
}

export async function saveApiKey(key: string): Promise<boolean> {
  let saved = false;
  await act(async () => {
    const { wantsApi, wantsAi, saved: current } = get();
    const forTranscription = wantsApi
      || (!wantsAi && (current?.ai.transcription.mode === "api" || !current?.authoring_consent));
    if (forTranscription && !await sendToGoogle()) return;
    if (wantsAi && !await sendTextToGoogle()) return;
    set({ keys: await postJSON<KeyStatus>(KEYS_URL, { provider: "gemini", key }) });
    if (forTranscription) await saveApiMode();
    if (wantsAi) await saveAiWriting("gemini", false);
    set({ wantsApi: false, wantsAi: false });
    saved = true;
  });
  return saved;
}

export function deleteApiKey(): Promise<void> {
  return act(async () => {
    const description = get().dbConnected
      ? "지우면 전사는 이 PC에서 하고 Gemini 작성은 꺼집니다. 저장한 데이터베이스 연결도 지웁니다."
      : "지우면 전사는 이 PC에서 하고 Gemini 작성은 꺼집니다.";
    const tool = toolWriter(get().saved?.authoring_consent?.provider);
    const ok = await askConfirm({
      title: "저장한 API 키를 지울까요?",
      description: tool ? `지우면 전사는 이 PC에서 합니다. ${tool.name} 작성 설정은 그대로입니다.` : description,
      confirmLabel: "키 지우기",
      danger: true,
    });
    if (!ok) return;
    dbLoadGeneration++;
    set({ wantsApi: false, wantsAi: false, db: null });
    set({ keys: await deleteJSON<KeyStatus>(KEYS_URL, { provider: "gemini" }, "API 키를 지우지 못했습니다") });
    adopt(await getJSON<Answer>(STATE_URL));
  });
}

export function chooseDataDir(): Promise<void> {
  return act(async () => {
    const result = await window.realminuteDesktop?.chooseDataDir();
    if (result && !result.ok) set({ error: result.error ?? "저장 위치를 바꾸지 못했습니다." });
  });
}

function clearDatabaseTest(): void {
  dbTestGeneration++;
  set({ dbTestMessage: "", dbTestOk: null });
}

export function setDatabaseDirty(dirty: boolean): void {
  dbInputGeneration++;
  clearDatabaseTest();
  set({ dbDirty: dirty });
}

function parseDbPayload(input: DatabaseInput) {
  const portText = input.port.trim();
  const port = Number(portText);
  if (!/^[0-9]{1,5}$/.test(portText) || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("포트는 1에서 65535 사이 숫자로 입력하세요.");
  }
  return {
    host: input.host.trim(),
    port,
    dbname: input.dbname.trim(),
    user: input.user.trim(),
    password: input.password,
  };
}

export async function testDatabase(input?: DatabaseInput): Promise<boolean> {
  let passed = false;
  await act(async () => {
    clearDatabaseTest();
    const generation = dbTestGeneration;
    try {
      await postJSON(DATABASE_TEST_URL, input ? parseDbPayload(input) : {});
      if (generation !== dbTestGeneration) return;
      set({ dbTestOk: true, dbTestMessage: "연결됨 · 읽기 전용 확인" });
      passed = true;
    } catch (err) {
      if (generation === dbTestGeneration) set({ dbTestOk: false, dbTestMessage: errMsg(err) });
    }
  });
  return passed;
}

const writerName = (provider: string) => {
  const tool = toolWriter(provider);
  return tool ? `${tool.name}(${tool.vendor})` : "Gemini";
};

const confirmSendingDatabase = (provider: string, confirmLabel: string) => askConfirm({
  title: "데이터베이스 문서 발췌를 보낼까요?",
  description: `검색한 문서 발췌(최대 4건, 각 500자)가 회의 글과 함께 ${writerName(provider)}로 전송됩니다.`,
  confirmLabel,
});

function applyDatabaseSave(db: DatabaseStatus): void {
  dbLoadGeneration++;
  set({ db, dbConnected: db.stored, dbSendTo: db.send_to });
  void loadAuthorChoices();
}

export function reconfirmDatabase(): Promise<void> {
  return act(async () => {
    const account = accountGeneration;
    const provider = get().saved?.authoring_consent?.provider;
    if (!provider || !await confirmSendingDatabase(provider, "보내기 허용")) return;
    if (account !== accountGeneration) return;
    set({ dbTestMessage: "", dbTestOk: null });
    const db = await postJSON<DatabaseStatus>(DATABASE_URL, { reconfirm: provider, consent: true });
    if (account === accountGeneration) applyDatabaseSave(db);
  });
}

export async function saveDatabase(input: DatabaseInput): Promise<boolean> {
  let saved = false;
  await act(async () => {
    const account = accountGeneration;
    const generation = dbInputGeneration;
    const payload = parseDbPayload(input);
    const provider = get().saved?.authoring_consent?.provider ?? "";
    if (!await confirmSendingDatabase(provider, "연결 저장")) return;
    if (generation !== dbInputGeneration) return;
    clearDatabaseTest();
    try {
      const db = await postJSON<DatabaseStatus>(DATABASE_URL, { ...payload, provider, consent: true });
      if (account !== accountGeneration) return;
      applyDatabaseSave(db);
      if (generation !== dbInputGeneration) return;
      set({ dbDirty: false, dbTestOk: true, dbTestMessage: "연결됨 · 읽기 전용 확인" });
      saved = true;
    } catch (err) {
      if (generation === dbInputGeneration) set({ dbTestOk: false, dbTestMessage: errMsg(err) });
    }
  });
  return saved;
}

export function deleteDatabase(): Promise<void> {
  return act(async () => {
    const account = accountGeneration;
    const ok = await askConfirm({
      title: "데이터베이스 연결을 끊을까요?",
      description: "저장한 접속 정보를 지웁니다. 이후 회의록은 데이터베이스를 참고하지 않습니다.",
      confirmLabel: "연결 끊기",
      danger: true,
    });
    if (!ok || account !== accountGeneration) return;
    const db = await deleteJSON<DatabaseStatus>(DATABASE_URL, {}, "데이터베이스 연결을 끊지 못했습니다");
    if (account !== accountGeneration) return;
    dbLoadGeneration++;
    clearDatabaseTest();
    set({ db, dbConnected: false, dbSendTo: "" });
    void loadAuthorChoices();
  });
}

export function resetFirstRun(): void {
  accountGeneration++;
  wikiLoadGeneration++;
  dbLoadGeneration++;
  dbInputGeneration++;
  dbTestGeneration++;
  set({ ...closed });
}

export const resetFirstRunForTest = resetFirstRun;
