const TAG = /<\/?[a-zA-Z][^>]*>/g;
const INTERNAL = /(?:<\/?[a-z][^>\s]*|stdout|stderr|returncode|종료\s*코드|step_finish|quota|HTTP\s*\d{3}|status=\d+|스킬 산출 파일|작업 식별자|자세히에서 기술|Traceback|\b[A-Za-z]+Error\b|\bException\b|(?:^|[^\p{L}\p{N}_])[/\\]\S|[/\\][^\s/\\]+[/\\]|[A-Za-z]:\\|minutes\/v\d+|[A-Za-z0-9_.-]+\.(?:py|log|md|json)|\b[a-z]+\.(?:timeout|rejected|failed)\b|\b[a-z_]+\s+(?:running|completed|error)\b|\b[a-z]{2,}\s+[a-z]{2,}\b)/iu;

export function cleanNoticeText(value: string): string {
  const text = value.replace(TAG, " ").replace(/\s+/g, " ").trim();
  if (!text || !/[가-힣]/.test(text) || INTERNAL.test(text)) return "회의록을 작성하는 중입니다.";
  return text;
}

export function cleanUserError(value: string): string {
  const text = value.replace(TAG, " ").replace(/\s+/g, " ").trim();
  if (!text) return "";
  if (!/[가-힣]/.test(text) || INTERNAL.test(text)) {
    if (/429|quota|한도/i.test(text)) return "사용 한도에 걸렸습니다. 잠시 뒤 다시 시도해 주세요.";
    if (/503|응답하지|unavailable/i.test(text)) return "서버가 응답하지 않습니다. 잠시 뒤 다시 시도해 주세요.";
    if (/401|인증|로그인|unauthorized/i.test(text)) return "로그인 인증이 필요합니다. 다시 로그인한 뒤 시도해 주세요.";
    if (/종료\s*코드|외부 프로그램/i.test(text)) return "외부 프로그램에서 오류가 났습니다. 잠시 뒤 다시 시도해 주세요.";
    if (/검토/i.test(text)) return "검토를 마치지 못했습니다. 작성본은 그대로 보존돼 있습니다. 다시 시도해 주세요.";
    return "작업이 끝나지 못했습니다. 잠시 뒤 다시 시도해 주세요.";
  }
  return text;
}
