export type RawComponent = { tag: string; astryx: string; line: number };

export const ALLOW_MARK = "astryx-allow:";

const GUARDED_SCOPE = "apps/web/src/";
const GUARDED_EXTENSIONS = /\.(tsx|jsx)$/;
const GUARDED_EXCLUDED = [/\/ui\//, /\.test\.tsx?$/];

export function isGuardedPath(path: string): boolean {
  const normalized = path.replaceAll("\\", "/");
  return normalized.startsWith(GUARDED_SCOPE)
    && GUARDED_EXTENSIONS.test(normalized)
    && !GUARDED_EXCLUDED.some((pattern) => pattern.test(normalized));
}

export function formatGuardReason(path: string, found: RawComponent[]): string {
  const lines = found.map((v) => `  - ${v.line}행: <${v.tag}> → Astryx ${v.astryx}`).join("\n");
  return [
    `[astryx-guard] ${path}에서 Astryx 부품을 가져오지 않고 직접 그린 JSX가 보입니다.`,
    "(행 번호는 이번에 제출한 내용 기준입니다.)",
    lines,
    "",
    "먼저 Astryx에서 맞는 부품을 가져와 쓸 수 있는지 확인하세요.",
    "정말 직접 그려야 한다면 해당 줄 바로 위에 {/* astryx-allow: 필요한 이유 */}를 남기고 다시 시도하세요.",
  ].join("\n");
}

export const ASTRYX_FOR_TAG: Record<string, string> = {
  button: "Button 또는 IconButton",
  input: "TextInput, CheckboxInput, DateInput, FileInput 등",
  textarea: "TextArea",
  select: "Selector",
  dialog: "Dialog 또는 AlertDialog",
  progress: "ProgressBar",
};

const JSX_PREFIX_WORDS = new Set([
  "return", "yield", "await", "case", "default", "else", "do", "in", "of",
]);

type ScanState = "code" | "line" | "block" | "single" | "double" | "template";

export function findRawComponents(source: string, allowWithinLines = 1): RawComponent[] {
  const code = blankNonCode(source);
  const allowLines = new Set<number>();
  for (const [index, text] of source.split("\n").entries()) {
    if (text.includes(ALLOW_MARK)) allowLines.add(index + 1);
  }
  const found: RawComponent[] = [];
  for (const match of code.matchAll(/<([a-z][a-z0-9-]*)(?=[\s/>])/g)) {
    const at = match.index ?? 0;
    const astryx = ASTRYX_FOR_TAG[match[1]];
    if (!astryx || !startsJsx(code, at)) continue;
    const line = lineAt(code, at);
    let allowed = false;
    for (let candidate = line; candidate >= 1 && candidate >= line - allowWithinLines; candidate--) {
      if (allowLines.has(candidate)) {
        allowed = true;
        break;
      }
    }
    if (!allowed) found.push({ tag: match[1], astryx, line });
  }
  return found;
}

function blankNonCode(source: string): string {
  const out = [...source];
  let state: ScanState = "code";
  for (let i = 0; i < source.length; i++) {
    const char = source[i];
    const next = source[i + 1];
    if (state === "code") {
      if (char === "/" && next === "/") state = "line";
      else if (char === "/" && next === "*") state = "block";
      else if (char === "'") state = "single";
      else if (char === '"') state = "double";
      else if (char === "`") state = "template";
      else continue;
      out[i] = " ";
      continue;
    }
    if (char === "\n") {
      out[i] = "\n";
      if (state === "line") state = "code";
      continue;
    }
    out[i] = " ";
    if (state === "block" && char === "*" && next === "/") {
      out[i + 1] = " ";
      i++;
      state = "code";
    } else if (state !== "block" && state !== "line" && char === closing(state) && !escaped(source, i)) {
      state = "code";
    }
  }
  return out.join("");
}

function closing(state: ScanState): string | null {
  if (state === "single") return "'";
  if (state === "double") return '"';
  if (state === "template") return "`";
  return null;
}

function escaped(source: string, index: number): boolean {
  let count = 0;
  for (let i = index - 1; i >= 0 && source[i] === "\\"; i--) count++;
  return count % 2 === 1;
}

function startsJsx(code: string, at: number): boolean {
  let i = at - 1;
  let sawNewline = false;
  while (i >= 0 && /\s/.test(code[i])) {
    if (code[i] === "\n") sawNewline = true;
    i--;
  }
  if (i < 0 || sawNewline) return true;
  const previous = code[i];
  if (!/[A-Za-z0-9_$)\]'"]/.test(previous)) return true;
  let start = i;
  while (start >= 0 && /[A-Za-z0-9_$]/.test(code[start])) start--;
  return JSX_PREFIX_WORDS.has(code.slice(start + 1, i + 1));
}

function lineAt(code: string, at: number): number {
  let line = 1;
  for (let i = 0; i < at; i++) if (code[i] === "\n") line++;
  return line;
}
