import type { Session } from "../../types.ts";

export function contextSourceLabel(source: { status: string; error_code?: string }): string {
  if (source.status === "ok") return "연결 확인";
  if (source.status === "disabled") return "사용하지 않음";
  const code = source.error_code ?? "";
  if (code === "unavailable" || code === "backend_error") return "확인하지 못함 · 백엔드 문제로 잠시 뒤 다시 시도해 주세요";
  if (code === "configuration_error") return "확인하지 못함 · 설정 문제로 관리자에게 문의하세요";
  if (code === "project_missing") return "확인하지 못함 · 사업 자료가 없어 관리자에게 문의하세요";
  if (code) return `확인하지 못함 · ${code} · 자료가 빠졌을 수 있습니다`;
  return "확인하지 못함 · 자료가 빠졌을 수 있습니다";
}

export function missingContextSources(status: Session["context_status"]): { key: string; source: { status: string; error_code?: string } }[] {
  const sources = status?.sources;
  if (!sources) return [];
  return Object.entries(sources)
    .filter((entry) => {
      const current = entry[1];
      return !!current && current.status !== "ok" && current.status !== "disabled";
    })
    .map(([key, source]) => ({ key, source }));
}
