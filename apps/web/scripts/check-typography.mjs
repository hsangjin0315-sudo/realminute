import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const web = dirname(dirname(fileURLToPath(import.meta.url)));
const source = join(web, "src");
const directTypography = [
  /\btext-\[(?:length:|[-+]?(?:\d|\.\d)|(?:calc|min|max|clamp)\()/,
  /\bfont-\[(?:number:|family-name:|generic-name:|\d)/,
  /\bfont(?:Size|Weight|Family)\s*:\s*(?!["']var\(--rm-)(?:["'][^"']+["']|\d)/,
  /\bfont-(?:size|weight|family)\s*:(?!\s*(?:var\(|inherit\b|revert(?:-layer)?\b|unset\b|initial\b))\s*[^;}\s]/,
];


function* files(directory) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) yield* files(path);
    else if (/\.(?:css|tsx?)$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)) yield path;
  }
}

const violations = [];
for (const file of files(source)) {
  if (file === join(source, "typography.css")) continue;
  for (const [index, line] of readFileSync(file, "utf8").split("\n").entries()) {
    if (directTypography.some((rule) => rule.test(line))) violations.push(`${relative(web, file)}:${index + 1}`);
  }
}

if (violations.length) {
  console.error("Use a role utility or a token from src/typography.css.\n" + violations.join("\n"));
  process.exitCode = 1;
}
