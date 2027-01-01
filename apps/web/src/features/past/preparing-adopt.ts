import type { Session } from "../../types.ts";
import type { DeviceMeeting } from "../note/device.ts";

export function idlePreparingOffer(
  selected: Session | null | undefined,
  device: DeviceMeeting,
  dock: boolean,
): string | null {
  if (!selected || dock) return null;
  if (selected.status !== "preparing") return null;
  if (device.at !== "none") return null;
  return selected.session_id;
}
