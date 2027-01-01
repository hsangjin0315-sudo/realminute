// 서버(render_pages.render_meetings)가 #app 요소의 data-* 로 넘겨 주는 실행 환경.
const root = typeof document !== "undefined" ? document.getElementById("app") : null;
const d = root?.dataset ?? {};

/** 서버가 `data-features`(공백 구분)로 알려 주는, 이 화면에서 되는 기능. */
export type Feature = "photo" | "hwpx" | "hide-hwpx-form" | "review" | "materials" | "wiki" | "wiki-menu" | "traces" | "local-paths" | "practice-run"
  | "app-header" | "accounts" | "upload-90mb" | "backup";

const PORTAL_FEATURES: Feature[] = ["photo", "hwpx", "review", "materials", "practice-run", "wiki-menu", "traces", "local-paths", "wiki"];

export const config = {
  features: d.features?.split(" ") ?? [...PORTAL_FEATURES],
  /** 회의 서버가 꺼져 있어 클라우드(apps/intake)가 이 화면을 대신 내보냈으면 true. */
  offline: d.offline === "1",
  deviceOffline: d.deviceOffline === "1",
  canLinkPhone: d.phoneLink === "1",
  phoneLinkClosed: d.phoneLink === "closed",
  publicOrigin: d.publicOrigin ?? "",
  onboarding: d.onboarding === "1",
  personalKey: d.personalKey === "1",
  captionInput: d.captionInput === "1",
  canLogout: d.logout !== "none",
  localAuth: d.authMode === "local",
  userEmail: d.userEmail ?? "",
  admin: d.admin === "1",
  guest: d.guest === "1",
  product: d.product ?? "RealMinute",
  developer: d.developer === "1",
};

export const has = (feature: Feature) => config.features.includes(feature);

export function offerFeature(feature: Feature, on: boolean): void {
  config.features = [...config.features.filter((f) => f !== feature), ...(on ? [feature] : [])];
}

export const WIKI_FEATURES = !config.offline && !config.deviceOffline && has("wiki");

export const ATTACH_MAX_COUNT = 10;
export const attachMaxMb = () => (has("upload-90mb") ? 90 : 512);
export const ATTACH_MAX_BYTES = attachMaxMb() * 1024 * 1024;
