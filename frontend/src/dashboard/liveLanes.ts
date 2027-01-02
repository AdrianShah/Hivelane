/**
 * What the live dashboard keeps of the room's lanes and conflicts beyond the
 * wire format, and when it lets go of them: alerts and decisions expire on the
 * relay's clock, a departed agent's lane stays greyed out for a while. Separate
 * from laneReducer.ts because replay shares that one and has its own rules here.
 *
 * Pure: callers pass the time, so it is unit-tested under node --test
 * (tests/unit/room-reducer.test.ts).
 */
import type { ConflictAlert, LaneState as WireLaneState, PendingUpdate, PlanUpdate, UserJoined } from '../types';
import { withEntry } from '../safeKey.ts';
import { conflictKey, replaceConflict } from './laneReducer.ts';

/** Matches server/decision.py CONFLICT_WINDOW_SECONDS. */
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

/** The room's lanes by user_id. */
export type Lanes = Record<string, LaneEntry>;

export const BLANK_ENTRY: LaneEntry = {
  ...BLANK_LANE,
  offlineSince: null,
  plan: null,
  branch: '',
  parent: '',
  subagentType: '',
  worktree: '',
};

/** Lanes after user_joined. */
export function laneJoined(prev: Lanes, item: UserJoined): Lanes {
  const prior = prev[item.user_id];
  const meta = {
    parent: item.parent ?? '',
    subagentType: item.subagent_type ?? '',
    worktree: item.worktree ?? '',
  };
  if (prior) {
    // A rejoin (or a member_update re-announce) restores the
    // greyed-out lane, history intact, and relabels it.
    const agent = item.agent && item.agent !== prior.agent ? item.agent : prior.agent;
    const same =
      agent === prior.agent &&
      prior.offlineSince == null &&
      meta.parent === prior.parent &&
      meta.subagentType === prior.subagentType &&
      meta.worktree === prior.worktree;
    if (same) return prev;
    return withEntry<LaneEntry>(prev, item.user_id, { ...prior, ...meta, agent, offlineSince: null });
  }
  return withEntry(prev, item.user_id, { ...BLANK_ENTRY, ...meta, agent: item.agent ?? 'unknown' });
}

/**
 * Lanes after user_left. The lane is kept, greyed out: one that silently
 * vanishes reads as "nobody to coordinate with" rather than "their
 * coordination just stopped". pruneOfflineLanes drops it after the TTL.
 */
export function laneLeft(prev: Lanes, userId: string, nowMs: number): Lanes {
  const prior = prev[userId];
  if (!prior || prior.offlineSince != null) return prev;
  return withEntry<LaneEntry>(prev, userId, { ...prior, offlineSince: nowMs });
}

/** Greys out every lane shown online whose agent is not in `present`. */
export function keepPresent(prev: Lanes, present: ReadonlySet<string>, nowMs: number): Lanes {
  let changed = false;
  const next: Lanes = {};
  for (const [id, lane] of Object.entries(prev)) {
    if (lane.offlineSince == null && !present.has(id)) {
      changed = true;
      next[id] = { ...lane, offlineSince: nowMs };
    } else {
      next[id] = lane;
    }
  }
  return changed ? next : prev;
}

function isExpired(event: { timestamp: number }, nowSeconds: number): boolean {
  return nowSeconds - event.timestamp > CONFLICT_TTL_SECONDS;
}

export function pruneExpired(prev: ConflictAlert[], nowSeconds: number): ConflictAlert[] {
  const next = prev.filter((c) => !isExpired(c, nowSeconds));
  return next.length === prev.length ? prev : next;
}

export function pruneLaneDecisions(prev: Lanes, nowSeconds: number): Lanes {
  let changed = false;
  const next: Lanes = {};
  for (const [id, lane] of Object.entries(prev)) {
    const kept = lane.decisions.filter((d) => !isExpired(d, nowSeconds));
    const planExpired = lane.plan != null && lane.plan.expires_at < nowSeconds;
    if (kept.length === lane.decisions.length && !planExpired) {
      next[id] = lane;
    } else {
      changed = true;
      next[id] = { ...lane, decisions: kept, plan: planExpired ? null : lane.plan };
    }
  }
  return changed ? next : prev;
}

export function pruneOfflineLanes(prev: Lanes, nowMs: number): Lanes {
  let changed = false;
  const next: Lanes = {};
  for (const [id, lane] of Object.entries(prev)) {
    if (lane.offlineSince != null && nowMs - lane.offlineSince > OFFLINE_LANE_TTL_MS) {
      changed = true;
    } else {
      next[id] = lane;
    }
  }
  return changed ? next : prev;
}

export function upsertConflict(prev: ConflictAlert[], next: ConflictAlert, nowSeconds: number): ConflictAlert[] {
  if (isExpired(next, nowSeconds)) {
    // Too old to show: it only clears this pair's earlier alert.
    const key = conflictKey(next);
    const without = prev.filter((c) => conflictKey(c) !== key);
    return without.length === prev.length ? prev : without;
  }
  const replaced = replaceConflict(prev, next);
  return replaced === prev ? prev : [...replaced].sort((a, b) => b.timestamp - a.timestamp);
}
