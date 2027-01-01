import type { MemoBlock } from "../src/types.ts";
import { toWire, type WireBlock } from "../src/features/note/memo-core.ts";
import { memoLinesOn, memoRead } from "../src/features/note/memo-sync-fake.ts";

export class MeetingServer {
  title = "";
  memoFile: WireBlock[] = [];

  peerTypes(lines: MemoBlock[]): void {
    this.memoFile = [...this.memoFile, ...toWire(lines)];
  }

  lines(): string[] {
    return this.memoFile.map((b) => b.text);
  }

  inputs(): Record<string, unknown> {
    return { memo_blocks: this.memoFile, ...memoRead(this.memoFile) };
  }

  memo(body: Record<string, any>): Response {
    if (typeof body.title === "string") this.title = body.title;
    if (body.memo_lines) {
      const out = memoLinesOn(this.memoFile, body);
      this.memoFile = out.blocks as WireBlock[];
      return Response.json(out.data, { status: out.status });
    }
    if (Array.isArray(body.memo_blocks)) {
      const known = new Set(this.memoFile.map((b) => b.id));
      this.memoFile = [...this.memoFile, ...(body.memo_blocks as WireBlock[]).filter((b) => !known.has(b.id))];
      return Response.json({ ok: false, block: "note-revision" }, { status: 412 });
    }
    return Response.json({ ok: true });
  }
}
