/**
 * When this browser last had a room's dashboard on screen, and the recap it
 * had not dismissed yet, so "While you were away" survives closing the tab.
 * Two or three timestamps per room in localStorage; none of it reaches the
 * relay. Storage may be unavailable, and then the recap covers open tabs only.
 */
import { normalizeRoomCode, relayWsBase } from '../relayUrl.ts';

const PREFIX = 'hivelane:last-seen:';

export interface LastSeen {
  /** Relay seconds. */
  at: number;
  /** The stretch a recap was showing for, or null. */
  unread: { from: number; to: number } | null;
}

function isTime(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

export function parseLastSeen(raw: string | null): LastSeen | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as { at?: unknown; unread?: { from?: unknown; to?: unknown } | null } | null;
    if (!isTime(value?.at)) return null;
    const { from, to } = value.unread ?? {};
    return { at: value.at, unread: isTime(from) && isTime(to) && from < to ? { from, to } : null };
  } catch {
    return null;
  }
}

/** Per relay and room, like the tokens in roomAccess.ts: codes repeat across relays. */
function key(roomId: string): string {
  return `${PREFIX}${relayWsBase()}|${normalizeRoomCode(roomId)}`;
}

export function loadLastSeen(roomId: string): LastSeen | null {
  try {
    return parseLastSeen(window.localStorage.getItem(key(roomId)));
  } catch {
    return null;
  }
}

export function saveLastSeen(roomId: string, { at, unread }: LastSeen): void {
  const seen: LastSeen = { at, unread: unread && { from: unread.from, to: unread.to } };
  try {
    window.localStorage.setItem(key(roomId), JSON.stringify(seen));
  } catch {
    // Not remembered: the next visit starts without a recap.
  }
}
