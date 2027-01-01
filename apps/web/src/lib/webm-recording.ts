type Element = { id: number; start: number; data: number; end: number; unknown: boolean };

const EBML = 0x1a45dfa3;
const SEGMENT = 0x18538067;
const CLUSTER = 0x1f43b675;
const INFO = 0x1549a966;
const TRACKS = 0x1654ae6b;
const TIMECODE = 0xe7;
const SIMPLE_BLOCK = 0xa3;
const BLOCK_GROUP = 0xa0;
const BLOCK = 0xa1;
const SCALE = 0x2ad7b1;

function vint(bytes: Uint8Array, at: number, keepMarker: boolean) {
  const first = bytes[at];
  const width = Math.clz32(first) - 23;
  if (width < 1 || width > 8 || at + width > bytes.length) throw new Error("Invalid EBML field");
  const marker = 1 << (8 - width);
  let value = keepMarker ? first : first - marker;
  let unknown = !keepMarker && value === marker - 1;
  for (let i = at + 1; i < at + width; i++) {
    value = value * 256 + bytes[i];
    unknown = unknown && bytes[i] === 255;
  }
  return { value, width, unknown };
}

function element(bytes: Uint8Array, at: number, limit: number): Element {
  const id = vint(bytes, at, true);
  const size = vint(bytes, at + id.width, false);
  const data = at + id.width + size.width;
  const end = size.unknown ? limit : data + size.value;
  if (end > limit || data > end) throw new Error("Truncated WebM element");
  return { id: id.value, start: at, data, end, unknown: size.unknown };
}

function children(bytes: Uint8Array, start: number, end: number): Element[] {
  const result: Element[] = [];
  for (let at = start; at < end;) {
    const child = element(bytes, at, end);
    if (child.unknown) throw new Error("Unknown WebM element size");
    result.push(child);
    at = child.end;
  }
  return result;
}

function uint(bytes: Uint8Array, start: number, end: number): number {
  let value = 0;
  for (let at = start; at < end; at++) value = value * 256 + bytes[at];
  return value;
}

function field(value: number, asSize = false): Uint8Array<ArrayBuffer> {
  let width = 1;
  while (value >= 2 ** (width * (asSize ? 7 : 8)) - Number(asSize)) width++;
  const bytes = new Uint8Array(width);
  for (let index = width - 1; index >= 0; index--) {
    bytes[index] = value % 256;
    value = Math.floor(value / 256);
  }
  if (asSize) bytes[0] |= 1 << (8 - width);
  return bytes;
}

function opusEnd(bytes: Uint8Array, block: Element, scale: number): number {
  const track = vint(bytes, block.data, false);
  const at = block.data + track.width;
  if (at + 4 > block.end || (bytes[at + 2] & 6) !== 0) throw new Error("Unsupported WebM audio block");
  const delta = (bytes[at] << 8) | bytes[at + 1];
  const toc = bytes[at + 3];
  const config = toc >> 3;
  const frameMs = config >= 16 ? 2.5 * 2 ** (config & 3)
    : config >= 12 ? 10 * 2 ** (config & 1)
    : [10, 20, 40, 60][config & 3];
  const count = [1, 2, 2, (bytes[at + 4] ?? 0) & 63][toc & 3];
  return (delta >= 32768 ? delta - 65536 : delta) + Math.ceil(count * frameMs * 1_000_000 / scale);
}

function appendSegment(blob: Blob, bytes: Uint8Array, offset: number, output: BlobPart[], first: boolean): number {
  const header = element(bytes, 0, bytes.length);
  const segment = element(bytes, header.end, bytes.length);
  if (header.id !== EBML || segment.id !== SEGMENT) throw new Error("Invalid WebM recording header");
  if (first) output.push(blob.slice(0, header.end), field(SEGMENT), new Uint8Array([255]));
  let scale = 1_000_000;
  let latest = 0;
  let foundCluster = false;
  for (let at = segment.data; at < segment.end;) {
    const part = element(bytes, at, segment.end);
    if (part.id === INFO) {
      const info = children(bytes, part.data, part.end).filter((item) => item.id !== 0x4489 && item.id !== 0xbf);
      const byScale = info.find((item) => item.id === SCALE);
      if (byScale) scale = uint(bytes, byScale.data, byScale.end);
      if (scale !== 1_000_000) throw new Error("Unsupported WebM time scale");
      if (first) {
        output.push(field(INFO), field(info.reduce((size, item) => size + item.end - item.start, 0), true));
        for (const item of info) output.push(blob.slice(item.start, item.end));
      }
    } else if (part.id === TRACKS && first) {
      output.push(blob.slice(part.start, part.end));
    } else if (part.id === CLUSTER) {
      const cluster = [];
      let end = part.data;
      while (end < part.end) {
        const item = element(bytes, end, part.end);
        if (part.unknown && item.id === CLUSTER) break;
        if (item.unknown) throw new Error("Unknown WebM cluster child size");
        cluster.push(item);
        end = item.end;
      }
      const clock = cluster.find((item) => item.id === TIMECODE);
      if (!clock) throw new Error("Missing WebM cluster timestamp");
      const time = uint(bytes, clock.data, clock.end);
      const rebased = field(time + offset);
      const payload = [];
      let size = 2 + rebased.byteLength;
      for (const item of cluster) {
        if (item.id === TIMECODE || item.id === 0xbf || item.id === 0xa7 || item.id === 0xab) continue;
        const block = item.id === SIMPLE_BLOCK ? item : item.id === BLOCK_GROUP
          ? children(bytes, item.data, item.end).find((child) => child.id === BLOCK) : undefined;
        if (block) {
          foundCluster = true;
          latest = Math.max(latest, time + opusEnd(bytes, block, scale));
        }
        payload.push(blob.slice(item.start, item.end));
        size += item.end - item.start;
      }
      output.push(field(CLUSTER), field(size, true), field(TIMECODE), field(rebased.byteLength, true), rebased, ...payload);
      at = end;
      continue;
    }
    if (part.unknown) throw new Error("Unknown WebM segment child size");
    at = part.end;
  }
  if (!foundCluster) throw new Error("Empty WebM segment");
  return offset + latest;
}

export async function recordingExport(parts: readonly Blob[], name: string, type: string): Promise<File> {
  const extension = type.startsWith("audio/mp4") ? "m4a" : "webm";
  if (extension !== "webm") return new File([...parts], `${name}.${extension}`, { type });
  const segments: Blob[][] = [];
  for (const part of parts) {
    const header = new Uint8Array(await part.slice(0, 4).arrayBuffer());
    if (!segments.length || (header.length === 4 && uint(header, 0, 4) === EBML)) segments.push([]);
    segments.at(-1)?.push(part);
  }
  if (segments.length < 2) return new File([...parts], `${name}.webm`, { type });
  const output: BlobPart[] = [];
  let offset = 0;
  for (const [index, segment] of segments.entries()) {
    const blob = new Blob(segment);
    offset = appendSegment(blob, new Uint8Array(await blob.arrayBuffer()), offset, output, index === 0);
  }
  return new File(output, `${name}.webm`, { type });
}
