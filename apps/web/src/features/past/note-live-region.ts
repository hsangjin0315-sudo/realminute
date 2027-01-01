import { createElement } from "react";
import { useStore } from "../../lib/store.ts";
import { noteAnnounce } from "./note-announce.ts";

export function NoteLiveRegion() {
  const { text } = useStore(noteAnnounce);
  return createElement("p", { role: "status", "aria-live": "polite", className: "sr-only" }, text);
}
