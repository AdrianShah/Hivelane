/**
 * Where a recap's events come from: the tab's own log, or the relay's history
 * for the stretch the tab missed, folded into a log of its own. Pure; asking
 * the relay for that history is useHistoryRequest.ts.
 */
import type { FeedEvent } from '../types';
import { eventTime, sortEvents } from '../replay.ts';
import { hasSafeKeys } from '../safeKey.ts';
import type { AwayWindow } from './away.ts';
import { createSessionLog, reduceSessionLog, type SessionLog } from './sessionLog.ts';

/**
 * Ask for this much history from before the absence. It holds the files you
 * edited before you left, and it shows how far back the history goes, which
 * the relay does not say: only the oldest is ever dropped, so one event from
 * before the absence proves that nothing after it is missing.
 */
export const HISTORY_LEAD_SECONDS = 4 * 3600;

/**
 * Events stamped as they are broadcast. Others can carry an older time
 * (room_settings: when they last changed; pending_update: when it was
 * reported), which would prove nothing about how far back history goes.
 */
const STAMPED_ON_BROADCAST = new Set<FeedEvent['type']>([
  'activity_update',
  'edit_decision',
  'conflict_alert',
  'user_joined',
  'user_left',
]);

/** The relay's history for an absence, folded into a log of its own. */
export interface RecapHistory {
  /** The absence it was fetched for. */
  from: number;
  to: number;
  log: SessionLog;
  /** It reaches back to before `from`. */
  complete: boolean;
  /** Since when it is known to hold everything; Infinity when it says nothing. */
  reaches: number;
  /** When the relay answered. */
  asOf: number;
}

/**
 * Kept apart from the live log on purpose: hours-old holds and edits would
 * otherwise turn up in this session's counts and lane states.
 */
export function foldHistory(
  events: readonly FeedEvent[],
  { from, to }: Pick<AwayWindow, 'from' | 'to'>,
  asOf = to,
): RecapHistory {
  const safe = events.filter((e) => hasSafeKeys(e as { user_id?: unknown; decision_id?: unknown }));
  const reaches = events.reduce(
    (oldest, e) => (STAMPED_ON_BROADCAST.has(e.type) ? Math.min(oldest, eventTime(e) ?? oldest) : oldest),
    Number.POSITIVE_INFINITY,
  );
  return {
    from,
    to,
    log: sortEvents(safe).reduce<SessionLog>(reduceSessionLog, createSessionLog()),
    complete: reaches <= from,
    reaches,
    asOf,
  };
}

/** How much a log knows about an absence, to pick the better of two partial ones. */
function known(log: SessionLog, { from, to }: AwayWindow): number {
  return (
    log.touches.filter((t) => t.timestamp >= from && t.timestamp <= to).length +
    log.timeline.filter((e) => e.timestamp <= to && e.lastSeen >= from).length
  );
}

/**
 * The log to recap an absence from, and whether some of it is missing. Null
 * when the tab was closed and there is no history (yet): the relay's catch-up
 * holds only each member's latest state, so counting it would be wrong.
 */
export function recapSource(
  away: AwayWindow,
  live: SessionLog,
  history: RecapHistory | null,
): { log: SessionLog; partial: boolean } | null {
  if (!away.partial) return { log: live, partial: false };
  const fetched = history?.from === away.from ? history : null;
  if (fetched && (away.closed || fetched.complete || known(fetched.log, away) >= known(live, away))) {
    return { log: fetched.log, partial: !(fetched.complete && fetched.to >= away.to) };
  }
  return away.closed ? null : { log: live, partial: true };
}
