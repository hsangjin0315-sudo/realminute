export function rangeSeqs(ranges: unknown): number[] | "malformed" {
  if (!Array.isArray(ranges) || ranges.length > 50000) return "malformed";
  const seqs: number[] = [];
  let end = 0;
  for (const r of ranges) {
    if (!Array.isArray(r) || r.length !== 2 || !Number.isSafeInteger(r[0])
        || !Number.isSafeInteger(r[1]) || r[0] < end || r[1] <= r[0] || r[1] > 100000) return "malformed";
    for (let seq = r[0]; seq < r[1]; seq += 1) seqs.push(seq);
    end = r[1];
  }
  return seqs;
}

const PLACES_SHOWN = 8;

export function gapPlacesText(gapTimes: unknown, seqs: number[]): string {
  const times = Array.isArray(gapTimes) ? gapTimes.filter((t): t is [string, string] =>
    Array.isArray(t) && t.length === 2 && t.every((v) => typeof v === "string")) : [];
  const more = (left: number, unit: string) => (left > 0 ? ` 외 ${left}${unit}` : "");
  const at = times.slice(0, PLACES_SHOWN).map(([a, b]) => `${a}–${b}`).join(", ")
    + more(times.length - PLACES_SHOWN, "곳");
  return `${at} (조각 ${seqs.slice(0, PLACES_SHOWN).join(", ")}번${more(seqs.length - PLACES_SHOWN, "개")})`;
}
