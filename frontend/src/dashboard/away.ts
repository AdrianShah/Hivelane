/**
 * Which stretch of time counts as away: a small state machine over when this
 * dashboard's tab was in the background or closed, and the ranges picked by
 * hand instead. It knows nothing of what happened then (recap.ts), and is
 * pure: the time is passed in (useAwayRecap.ts owns the timers).
 *
 * All times are relay seconds (serverClock.ts), like the log's own timestamps.
 */
import type { LastSeen } from './lastSeen.ts';

/** Shorter absences get no recap: a glance at another tab misses nothing. */
export const MIN_AWAY_SECONDS = 60;
/**
 * Leaving again this soon after coming back continues the same absence, so
 * flicking past the tab does not swap an unread recap for a shorter one.
 */
export const GLANCE_SECONDS = 60;
/**
 * A dead socket is often noticed only after the tab is back (a laptop waking
 * up), so a drop this soon after returning counts against the absence.
 */
export const LATE_DROP_SECONDS = 30;

export interface AwayWindow {
  from: number;
  to: number;
  /** This tab did not receive all of it (closed, or the connection was down). */
  partial: boolean;
  /** The tab was closed for part of it, so only the relay's history can tell. */
  closed: boolean;
}

export interface AwayState {
  /** When the room was last known to be on screen; null before it has been. */
  seenAt: number | null;
  /** When the tab went to the background; null while it is showing. */
  hiddenAt: number | null;
  /** The connection was down at some point since hiddenAt. */
  dropped: boolean;
  /** hiddenAt comes from an earlier visit: this tab was not open since then. */
  closed: boolean;
  /** The absence to recap; null when there is none, or it was dismissed. */
  window: AwayWindow | null;
}

export type AwayAction =
  /** Still on screen. Sent regularly, so a gap means the computer slept. */
  | { type: 'tick'; at: number }
  | { type: 'hide'; at: number; connected: boolean }
  | { type: 'show'; at: number }
  | { type: 'drop'; at: number }
  /** The relay has no history to give: only what this tab saw is left. */
  | { type: 'no-history'; openedAt: number }
  | { type: 'dismiss' };

export const NOT_AWAY: AwayState = { seenAt: null, hiddenAt: null, dropped: false, closed: false, window: null };

/**
 * Where a newly opened tab starts: away since this browser last saw the room,
 * with the recap that was still unread then.
 */
export function restoreAway(seen: LastSeen | null, now: number, visible: boolean): AwayState {
  if (!seen) return visible ? { ...NOT_AWAY, seenAt: now } : { ...NOT_AWAY, hiddenAt: now };
  const state: AwayState = {
    seenAt: null,
    hiddenAt: Math.min(seen.at, now),
    dropped: true,
    closed: true,
    window: seen.unread ? { ...seen.unread, partial: true, closed: true } : null,
  };
  return visible ? reduceAway(state, { type: 'show', at: now }) : state;
}

/**
 * A visible tab's timers run on time, so a long silence is a computer that
 * slept. Checked on hiding too: on waking, that event can come before the
 * first tick, and would otherwise pass the whole night off as watched.
 */
function catchUp(state: AwayState, at: number): AwayState {
  const { seenAt } = state;
  if (seenAt == null || at - seenAt < MIN_AWAY_SECONDS) return { ...state, seenAt: at };
  return reduceAway({ ...state, hiddenAt: seenAt, dropped: true, closed: false }, { type: 'show', at });
}

export function reduceAway(state: AwayState, action: AwayAction): AwayState {
  const { hiddenAt, window } = state;
  switch (action.type) {
    case 'tick':
      return hiddenAt != null ? state : catchUp(state, action.at);

    case 'hide':
      return hiddenAt != null
        ? state
        : { ...catchUp(state, action.at), hiddenAt: action.at, dropped: !action.connected, closed: false };

    case 'show': {
      if (hiddenAt == null) return state;
      const back = { ...state, seenAt: action.at, hiddenAt: null, dropped: false, closed: false };
      if (window && hiddenAt - window.to < GLANCE_SECONDS) {
        return {
          ...back,
          window: {
            from: window.from,
            to: action.at,
            partial: window.partial || state.dropped,
            closed: window.closed || state.closed,
          },
        };
      }
      if (action.at - hiddenAt < MIN_AWAY_SECONDS) return back;
      return {
        ...back,
        window: { from: hiddenAt, to: action.at, partial: state.dropped, closed: state.closed },
      };
    }

    case 'drop':
      if (hiddenAt != null) return state.dropped ? state : { ...state, dropped: true };
      if (window && !window.partial && action.at - window.to < LATE_DROP_SECONDS) {
        return { ...state, window: { ...window, partial: true } };
      }
      return state;

    case 'no-history': {
      if (!window?.closed) return state;
      // A tab opened in the background still saw what came after it opened.
      const from = Math.max(window.from, action.openedAt);
      return {
        ...state,
        window: window.to - from < MIN_AWAY_SECONDS ? null : { ...window, from, closed: false },
      };
    }

    case 'dismiss':
      return window ? { ...state, window: null } : state;
  }
}

/** A stretch of time picked by hand instead of an absence. */
export type RecapRange = 'hour' | 'today';

/**
 * The time a picked range covers. `completeSince` is when this tab last
 * (re)connected: before that only the relay's history can tell.
 */
export function rangeWindow(range: RecapRange, now: number, completeSince: number): AwayWindow {
  const from = range === 'hour' ? now - 3600 : new Date(now * 1000).setHours(0, 0, 0, 0) / 1000;
  const missed = from < completeSince;
  return { from, to: now, partial: missed, closed: missed };
}

/** What is left of a picked range when the relay has no history to give. */
export function clipRange(window: AwayWindow, completeSince: number): AwayWindow {
  if (!window.closed) return window;
  return { ...window, from: Math.min(window.to, Math.max(window.from, completeSince)), closed: false };
}
