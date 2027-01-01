import { config, type Feature } from "./config.ts";

const PRODUCT: Feature[] = ["app-header", "accounts", "upload-90mb"];

export function asProductPage(on: boolean): void {
  config.features = [...config.features.filter((f) => !(PRODUCT as string[]).includes(f)), ...(on ? PRODUCT : [])];
}
