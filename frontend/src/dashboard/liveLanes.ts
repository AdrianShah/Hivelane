/**
 * What the live dashboard keeps of the room's lanes and conflicts beyond the
 * wire format, and when it lets go of them: alerts and decisions expire on the
 * relay's clock, a departed agent's lane stays greyed out for a while. Separate
 * from laneReducer.ts because replay shares that one and has its own rules here.
 *
 * Pure apart from reading the clock, so node --test can load it.
 */
import type { ConflictAlert, LaneState as WireLaneState, PendingUpdate, PlanUpdate } from '../types';
import { serverNowSeconds } from '../serverClock.ts';
import { conflictKey, replaceConflict } from './laneReducer.ts';

/** Matches server/room.py CONFLICT_WINDOW_SECONDS. */
const CONFLICT_TTL_SECONDS = 120;
/** How long a departed agent's greyed-out lane stays up before it is dropped. */
const OFFLINE_LANE_TTL_MS = 10 * 60 * 1000;

const BLANK_LANE: WireLaneState = {
  caption: null,
  changes: [],
  prompt: null,
  intent: null,
  decisions: [],
  agent: 'unknown',
  timestamp: null,
};

/**
 * A lane plus when its agent left the room (ms epoch, local clock, user_left
 * carries no timestamp), or null while connected. Kept here rather than in
 * LaneState because it is dashboard bookkeeping, not part of the wire format.
 */
export type LaneEntry = WireLaneState & {
  offlineSince: number | null;
  /** Latest declared plan (dropped once expires_at passes). */
  plan: PlanUpdate | null;
  /** Branch from the latest activity_update; empty when unknown. */
  branch: string;
  /** Latest unpushed-work report per repo (pending_update). */
  pending?: PendingUpdate[];
  /** Lane metadata from user_joined: the parent lane of a subagent, its type, its worktree. */
  parent: string;
  subagentType: string;
  worktree: string;
};

export const BLANK_ENTRY: LaneEntry = {
  ...BLANK_LANE,
  offlineSince: null,
  plan: null,
  branch: '',
  parent: '',
  subagentType: '',
  worktree: '',
};

function isExpired(event: { timestamp: number }, nowSeconds: number): boolean {
  return nowSeconds - event.timestamp > CONFLICT_TTL_SECONDS;
}

export function pruneExpired(prev: ConflictAlert[]): ConflictAlert[] {
  const now = serverNowSeconds();
  const next = prev.filter((c) => !isExpired(c, now));
  return next.length === prev.length ? prev : next;
}

export function pruneLaneDecisions(prev: Record<string, LaneEntry>): Record<string, LaneEntry> {
  const now = serverNowSeconds();
  let changed = false;
  const next: Record<string, LaneEntry> = {};
  for (const [id, lane] of Object.entries(prev)) {
    const kept = lane.decisions.filter((d) => !isExpired(d, now));
    const planExpired = lane.plan != null && lane.plan.expires_at < now;
    if (kept.length === lane.decisions.length && !planExpired) {
      next[id] = lane;
    } else {
      changed = true;
      next[id] = { ...lane, decisions: kept, plan: planExpired ? null : lane.plan };
    }
  }
  return changed ? next : prev;
}

export function pruneOfflineLanes(prev: Record<string, LaneEntry>): Record<string, LaneEntry> {
  const now = Date.now();
  let changed = false;
  const next: Record<string, LaneEntry> = {};
  for (const [id, lane] of Object.entries(prev)) {
    if (lane.offlineSince != null && now - lane.offlineSince > OFFLINE_LANE_TTL_MS) {
      changed = true;
    } else {
      next[id] = lane;
    }
  }
  return changed ? next : prev;
}

export function upsertConflict(prev: ConflictAlert[], next: ConflictAlert): ConflictAlert[] {
  if (isExpired(next, serverNowSeconds())) {
    // Too old to show: it only clears this pair's earlier alert.
    const key = conflictKey(next);
    const without = prev.filter((c) => conflictKey(c) !== key);
    return without.length === prev.length ? prev : without;
  }
  const replaced = replaceConflict(prev, next);
  return replaced === prev ? prev : [...replaced].sort((a, b) => b.timestamp - a.timestamp);
}
