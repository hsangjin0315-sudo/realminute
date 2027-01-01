export interface Comment { line: number; text: string }

const ALLOW = /repo-rule-allow: ([\w-]+) until=(\d{4}-\d\d-\d\d) by=\S+ reason=\S/;
const TASK_REF = /(?<![\w/&#-])#\d{2,5}\b|\b(?:issue|PR)\s+#?\d{2,5}\b|이슈\s*#?\d{2,5}(?![\d가-힣])/;
const GUARD = /\.get\(\)\.\w*[sS]id\b|[!=]==\s*\w*[iI]d\b|\b\w*[iI]d\s*[!=]==|\b(?:stale|valid|isCurrent|isStale|alive|mine|current\w*)\(|\w*(?:Seq|Gen|[gG]eneration|Token)\s*[!=]==|[!=]==\s*\w*(?:Seq|Gen|[gG]eneration|Token)\b|\.aborted\b|\w*[sS]idRef\.current|\.active\(\)/g;
const WRITE = /(?<![.\w])set(?!Timeout|Interval|Immediate)[A-Z]\w*\(|\b\w*[sS]tore\.set\(|\b\w*[sS]tore\(\)\.set\(/g;
const SOURCE_READ = /readFileSync\([^;)]*?\.(?:tsx?|py)\b/g;
const BROWSER_DIALOG = /(?<![.\w$])(?:(?:window|globalThis|self)\.)?(?:confirm|alert|prompt)\(/g;
const RAW_FETCH = /(?<![.\w$])(?:(?:window|globalThis|self)\.)?fetch\(/g;
const MODEL_NAMES = ["spark", "opus", "gemini", "claude", "codex", "opencode", "local-llm"];
const MODEL_NAME = new RegExp(`(["'\`])(?:${MODEL_NAMES.join("|")})\\1`, "g");
const RETIRED_WORDS = /<!-- retired-words -->\n([\s\S]*?)<!-- \/retired-words -->/;

export function allowed(line: string, rule: string, today = new Date().toISOString().slice(0, 10)): boolean {
  const match = ALLOW.exec(line);
  return !!match && match[1] === rule && !Number.isNaN(Date.parse(match[2])) && match[2] >= today;
}

export function parseSource(source: string): { code: string; shown: string; comments: Comment[] } {
  const out = source.split("");
  const shown = source.split("");
  const comments: Comment[] = [];
  const blank = (from: number, to: number, comment = false) => {
    for (let k = from; k < to; k++) {
      if (out[k] === "\n") continue;
      out[k] = " ";
      if (comment) shown[k] = " ";
    }
  };
  const lineAt = (at: number) => source.slice(0, at).split("\n").length;
  const templates: number[] = [];
  let depth = 0;
  let i = 0;

  const readTemplate = () => {
    const start = i;
    while (i < source.length) {
      if (source[i] === "\\") { i += 2; continue; }
      if (source[i] === "`") { blank(start, i); i++; return; }
      if (source[i] === "$" && source[i + 1] === "{") {
        blank(start, i);
        i += 2;
        templates.push(depth);
        depth = 0;
        return;
      }
      i++;
    }
    blank(start, i);
  };

  const regexMayStart = () => {
    const before = out.slice(Math.max(0, i - 80), i).join("").trimEnd();
    return before === "" || /[(,=:[!&|?{};]$/.test(before) || /\b(?:return|typeof|case)$/.test(before);
  };

  while (i < source.length) {
    const c = source[i];
    if (c === "/" && source[i + 1] === "/") {
      let end = source.indexOf("\n", i);
      if (end < 0) end = source.length;
      comments.push({ line: lineAt(i), text: source.slice(i, end) });
      blank(i, end, true);
      i = end;
    } else if (c === "/" && source[i + 1] === "*") {
      let end = source.indexOf("*/", i + 2);
      end = end < 0 ? source.length : end + 2;
      const first = lineAt(i);
      source.slice(i, end).split("\n").forEach((text, offset) => comments.push({ line: first + offset, text }));
      blank(i, end, true);
      i = end;
    } else if (c === "/" && source[i + 1] !== ">" && regexMayStart()) {
      const start = i++;
      let inClass = false;
      while (i < source.length && source[i] !== "\n" && (source[i] !== "/" || inClass)) {
        if (source[i] === "\\") i++;
        else if (source[i] === "[") inClass = true;
        else if (source[i] === "]") inClass = false;
        i++;
      }
      i++;
      blank(start, Math.min(i, source.length));
    } else if (c === '"' || c === "'") {
      const start = i++;
      while (i < source.length && source[i] !== c && source[i] !== "\n") i += source[i] === "\\" ? 2 : 1;
      if (source[i] === c) i++;
      blank(start, i);
    } else if (c === "`") {
      i++;
      readTemplate();
    } else if (c === "{") {
      depth++;
      i++;
    } else if (c === "}") {
      i++;
      if (depth === 0 && templates.length) {
        depth = templates.pop() as number;
        readTemplate();
      } else {
        depth--;
      }
    } else {
      i++;
    }
  }
  return { code: out.join(""), shown: shown.join(""), comments };
}

export function taskRefLines(source: string): number[] {
  const lines = source.split("\n");
  const found = parseSource(source).comments
    .filter(({ line, text }) => TASK_REF.test(text) && !allowed(lines[line - 1], "task-ref"))
    .map(({ line }) => line);
  return [...new Set(found)];
}

function closing(code: string, open: number, left: string, right: string): number {
  let depth = 0;
  for (let k = open; k < code.length; k++) {
    if (code[k] === left) depth++;
    else if (code[k] === right && --depth === 0) return k;
  }
  return -1;
}

function bodyStart(code: string, afterAsync: number): number {
  const head = /^\s*(?:function\b\s*\*?\s*)?(?:[\w$]+\s*)?(?:<[^(]*>\s*)?/.exec(code.slice(afterAsync));
  let k = afterAsync + (head ? head[0].length : 0);
  if (code[k] === "(") {
    k = closing(code, k, "(", ")");
    if (k < 0) return -1;
    k++;
  }
  let angle = 0;
  for (; k < code.length; k++) {
    if (code.startsWith("=>", k)) {
      if (angle > 0) { k++; continue; }
      k += 2;
      while (/\s/.test(code[k] ?? "")) k++;
      return code[k] === "{" ? k : -1;
    }
    if (code[k] === "<") angle++;
    else if (code[k] === ">") angle--;
    else if (code[k] === "{" && angle === 0) {
      if (/:\s*$/.test(code.slice(0, k))) {
        k = closing(code, k, "{", "}");
        if (k < 0) return -1;
      } else {
        return k;
      }
    } else if (code[k] === ";" && angle === 0) {
      return -1;
    }
  }
  return -1;
}

function blankEarlyExits(body: string): string {
  const out = body.split("");
  const stack: number[] = [];
  for (let k = 0; k < body.length; k++) {
    if (body[k] === "{") stack.push(k);
    else if (body[k] === "}") {
      const open = stack.pop();
      if (open === undefined) continue;
      const before = body.slice(0, open).trimEnd();
      if (!before.endsWith(")") || !/\b(?:return|throw)\b[^;{}]*;?\s*$/.test(body.slice(open + 1, k))) continue;
      let depth = 0;
      let paren = before.length - 1;
      for (; paren >= 0; paren--) {
        if (before[paren] === ")") depth++;
        else if (before[paren] === "(" && --depth === 0) break;
      }
      if (!/\bif\s*$/.test(before.slice(0, Math.max(paren, 0)))) continue;
      const quiet = body.slice(open + 1, k).replace(/\bawait\b/g, (m) => " ".repeat(m.length)).replace(GUARD, (m) => " ".repeat(m.length));
      for (let m = 0; m < quiet.length; m++) out[open + 1 + m] = quiet[m];
    }
  }
  return out.join("");
}

export function unguardedWriteLines(source: string): number[] {
  const { code } = parseSource(source);
  const lines = source.split("\n");
  const found = new Set<number>();
  for (const asyncWord of code.matchAll(/\basync\b/g)) {
    const open = bodyStart(code, (asyncWord.index ?? 0) + asyncWord[0].length);
    if (open < 0) continue;
    const end = closing(code, open, "{", "}");
    if (end < 0) continue;
    const body = blankEarlyExits(code.slice(open, end + 1));
    const events = [
      ...[...body.matchAll(/\bawait\b/g)].map((m) => [m.index ?? 0, "await"] as const),
      ...[...body.matchAll(GUARD)].map((m) => [m.index ?? 0, "guard"] as const),
      ...[...body.matchAll(WRITE)].map((m) => [m.index ?? 0, "write"] as const),
    ].sort((a, b) => a[0] - b[0]);
    let pending = false;
    for (const [at, kind] of events) {
      if (kind === "await") pending = true;
      else if (kind === "guard") pending = false;
      else if (pending) {
        const line = code.slice(0, open + at).split("\n").length;
        if (!allowed(lines[line - 1], "unguarded-write")) found.add(line);
      }
    }
  }
  return [...found].sort((a, b) => a - b);
}

export function sourceReadLines(source: string): number[] {
  const lines = source.split("\n");
  const found = new Set<number>();
  for (const match of source.matchAll(SOURCE_READ)) {
    const line = source.slice(0, match.index).split("\n").length;
    if (!allowed(lines[line - 1], "source-read")) found.add(line);
  }
  return [...found];
}

function matchLines(text: string, pattern: RegExp, lines: string[], rule: string): number[] {
  const found = new Set<number>();
  for (const match of text.matchAll(pattern)) {
    const line = text.slice(0, match.index).split("\n").length;
    if (!allowed(lines[line - 1], rule)) found.add(line);
  }
  return [...found];
}

export function browserDialogLines(source: string): number[] {
  return matchLines(parseSource(source).code, BROWSER_DIALOG, source.split("\n"), "browser-dialog");
}

export function rawFetchLines(source: string): number[] {
  return matchLines(parseSource(source).code, RAW_FETCH, source.split("\n"), "raw-fetch");
}

export function retiredWords(principles: string): string[] {
  const table = RETIRED_WORDS.exec(principles)?.[1] ?? "";
  return table.split("\n").slice(2).map((row) => row.split("|")[1]?.trim() ?? "").filter(Boolean);
}

export function modelNameLines(source: string): number[] {
  return matchLines(parseSource(source).shown, MODEL_NAME, source.split("\n"), "model-name");
}

export function retiredWordLines(source: string, words: string[]): number[] {
  if (words.length === 0) return [];
  const pattern = new RegExp(words.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "g");
  return matchLines(parseSource(source).shown, pattern, source.split("\n"), "retired-word");
}
