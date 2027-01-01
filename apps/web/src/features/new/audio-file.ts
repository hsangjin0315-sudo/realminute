const AUDIO_MIME: Record<string, string> = {
  m4a: "audio/mp4", mp4: "audio/mp4", mp3: "audio/mpeg",
  wav: "audio/wav", ogg: "audio/ogg", opus: "audio/ogg",
  flac: "audio/flac", aac: "audio/aac", webm: "audio/webm",
};

export function audioMime(name: string): string | undefined {
  const extension = name.split(".").pop()?.toLowerCase() ?? "";
  return Object.hasOwn(AUDIO_MIME, extension) ? AUDIO_MIME[extension] : undefined;
}

export function audioFileError(file: Pick<File, "name" | "size">, maxBytes: number): string | null {
  if (!file.size) return "빈 파일입니다. 음성이 있는 녹음 파일을 선택하세요.";
  if (file.size > maxBytes) return `음성 파일은 ${Math.round(maxBytes / 1024 / 1024)}MB 이하만 올릴 수 있습니다.`;
  if (!audioMime(file.name)) return "M4A, MP3, WAV, OGG, FLAC, AAC, WebM 음성 파일을 선택하세요.";
  return null;
}

export function validMeetingDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith("0000")) return false;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
}
