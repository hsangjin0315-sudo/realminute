//   REALMINUTE_WEB_OUT            output folder (default: dist/)
//   REALMINUTE_WEB_EXTRA_SOURCES  extra files Tailwind scans for class names, separated by ":" — for a host's own
//                                 server-rendered pages (sign-in, admin) that reuse the app's styles
// SOURCE_HASH covers package-lock.json, vite.config.ts and src/ without tests. A host that commits the build compares
// it with the source it pinned, which catches a source change shipped without a rebuild.
import { createHash } from "node:crypto";
import { copyFileSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { captionProcessor } from "./src/lib/caption-processor.ts";

const OUT = process.env.REALMINUTE_WEB_OUT || join(import.meta.dirname, "dist");
const EXTRA_SOURCES = (process.env.REALMINUTE_WEB_EXTRA_SOURCES || "").split(":").filter(Boolean);

export function sourceHash(root = import.meta.dirname): string {
  const files = ["package-lock.json", "vite.config.ts",
    ...readdirSync(join(root, "src"), { recursive: true, withFileTypes: true })
      .filter((d) => d.isFile() && !d.name.endsWith(".test.ts"))
      .map((d) => join(d.parentPath, d.name).slice(root.length + 1))].sort();
  const h = createHash("sha256");
  for (const f of files) h.update(f.replaceAll("\\", "/") + "\0").update(readFileSync(join(root, f)));
  return h.digest("hex");
}

export default defineConfig({
  root: import.meta.dirname,
  base: "./",
  plugins: [{
    name: "extra-tailwind-sources",
    enforce: "pre",
    transform(code, id) {
      if (!EXTRA_SOURCES.length || !id.split("?")[0].endsWith("/src/app.css")) return null;
      const lines = EXTRA_SOURCES.map((p) => `@source ${JSON.stringify(p)};`).join("\n");
      return `${code}\n${lines}\n`;
    },
  }, react(), tailwindcss(), {
    name: "source-hash",
    closeBundle() {
      copyFileSync(join(import.meta.dirname, "LICENSE-Pretendard.md"), join(OUT, "LICENSE-Pretendard.md"));
      writeFileSync(join(OUT, "caption-processor.js"), captionProcessor);
      writeFileSync(join(OUT, ".assetsignore"), "meetings-app.wasm\n");
      writeFileSync(join(OUT, "SOURCE_HASH"), sourceHash() + "\n");
    },
  }],
  build: {
    outDir: OUT,
    emptyOutDir: true,
    cssCodeSplit: false,
    assetsInlineLimit: (file) => file.endsWith(".woff2") ? false : undefined,
    target: "es2022",
    rolldownOptions: {
      input: "src/main.tsx",
      output: {
        entryFileNames: "meetings-app.js",
        assetFileNames: ({ names }) => names.some((name) => name.endsWith(".woff2"))
          ? "meetings-font-[hash][extname]"
          : "meetings-app[extname]",
        codeSplitting: false,
        comments: { legal: true },
      },
    },
  },
});
