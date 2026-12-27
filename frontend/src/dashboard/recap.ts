/**
 * "While you were away": what the room did while this dashboard's tab was in
 * the background. Two pure halves, so both are unit-tested: a small state
 * machine that decides which stretch of time counts as away, and a view over
 * the session log for that stretch. Nothing here talks to the relay.
 *
 * All times are relay seconds (serverClock.ts), like the log's own timestamps.
 */
import type { ConflictAlert } from '../types';
import { baseName, names, plural } from './headline.ts';
import { normPath } from './paths.ts';
import {
  MAX_TIMELINE,
  MAX_TOUCHES,
  type SessionLog,
  type TimelineEntry,
  type TimelineKind,
} from './sessionLog.ts';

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
  /** The connection was down for part of it: the relay does not resend what was missed. */
  partial: boolean;
}

export interface AwayState {
  /** When the tab went to the background; null while it is showing. */
  hiddenAt: number | null;
  /** The connection was down at some point since hiddenAt. */
  dropped: boolean;
  /** The absence to recap; null when there is none, or it was dismissed. */
  window: AwayWindow | null;
}

export type AwayAction =
  | { type: 'hide'; at: number; connected: boolean }
  | { type: 'show'; at: number }
  | { type: 'drop'; at: number }
  | { type: 'dismiss' };

export const NOT_AWAY: AwayState = { hiddenAt: null, dropped: false, window: null };

export function reduceAway(state: AwayState, action: AwayAction): AwayState {
  const { hiddenAt, window } = state;
  switch (action.type) {
    case 'hide':
      return hiddenAt != null ? state : { ...state, hiddenAt: action.at, dropped: !action.connected };

    case 'show': {
      if (hiddenAt == null) return state;
      const back = { ...state, hiddenAt: null, dropped: false };
      if (window && hiddenAt - window.to < GLANCE_SECONDS) {
        return {
          ...back,
          window: { from: window.from, to: action.at, partial: window.partial || state.dropped },
        };
      }
      if (action.at - hiddenAt < MIN_AWAY_SECONDS) return back;
      return { ...back, window: { from: hiddenAt, to: action.at, partial: state.dropped } };
    }

    case 'drop':
      if (hiddenAt != null) return state.dropped ? state : { ...state, dropped: true };
      if (window && !window.partial && action.at - window.to < LATE_DROP_SECONDS) {
        return { ...state, window: { ...window, partial: true } };
      }
      return state;

    case 'dismiss':
      return window ? { ...state, window: null } : state;
  }
}

export interface RecapCollision {
  key: string;
  kind: TimelineKind;
  /** Decisions: the person held or warned. Conflicts: everyone involved. */
  users: string[];
  file_path: string;
  count: number;
  /** Latest sighting while away. */
  timestamp: number;
  /** Still held, or still overlapping, right now. */
  active: boolean;
}

export interface RecapPerson {
  user_id: string;
  edits: number;
  /** Most recently edited first. */
  files: string[];
  /** What they last said they were doing while away, if anything. */
  intent: string | null;
}

export interface RecapPlan {
  user_id: string;
  summary: string;
  files: string[];
}

export interface Recap {
  edits: number;
  files: number;
  held: number;
  overlaps: number;
  warned: number;
  /** Still active first, then holds, overlaps and warnings, newest first. */
  collisions: RecapCollision[];
  /** Most edits first. */
  people: RecapPerson[];
  plans: RecapPlan[];
  /** Some of what happened is missing (a dropped connection, or a full log). */
  partial: boolean;
}

export interface RecapContext {
  /** Edits held right now. */
  held: { decision_id: string }[];
  /** Overlaps live right now. */
  conflicts: Pick<ConflictAlert, 'users' | 'file_path'>[];
  nowSeconds: number;
}

const KIND_ORDER: Record<TimelineKind, number> = { block: 0, conflict: 1, warn: 2 };

function pairKey(file: string, users: string[]): string {
  return JSON.stringify([normPath(file), ...[...users].sort()]);
}

function collisionsIn(entries: TimelineEntry[], { held, conflicts }: RecapContext): RecapCollision[] {
  const heldIds = new Set(held.map((h) => h.decision_id));
  const livePairs = new Set(conflicts.map((c) => pairKey(c.file_path, c.users)));
  const groups = new Map<string, RecapCollision>();
  for (const entry of entries) {
    const users = entry.kind === 'conflict' ? entry.users : entry.users.slice(0, 1);
    const pair = pairKey(entry.file_path, users);
    const key = `${entry.kind}|${pair}`;
    const active =
      entry.kind === 'conflict'
        ? livePairs.has(pair)
        : entry.kind === 'block' && heldIds.has(entry.decision?.decision_id ?? '');
    const prior = groups.get(key);
    groups.set(key, {
      key,
      kind: entry.kind,
      users,
      file_path: entry.file_path,
      count: (prior?.count ?? 0) + 1,
      timestamp: Math.max(prior?.timestamp ?? 0, entry.lastSeen),
      active: active || (prior?.active ?? false),
    });
  }
  return [...groups.values()].sort(
    (a, b) =>
      Number(b.active) - Number(a.active) ||
      KIND_ORDER[a.kind] - KIND_ORDER[b.kind] ||
      b.timestamp - a.timestamp,
  );
}

/** What happened between `away.from` and `away.to`, or null when nothing did. */
export function buildRecap(log: SessionLog, away: AwayWindow, context: RecapContext): Recap | null {
  const { from, to } = away;
  const inWindow = (ts: number) => ts >= from && ts <= to;

  const files = new Set<string>();
  const byPerson = new Map<string, { edits: number; files: Set<string>; intent: string | null }>();
  let edits = 0;
  // Newest first, so each person's files and intent come out latest first.
  for (let i = log.touches.length - 1; i >= 0; i -= 1) {
    const touch = log.touches[i];
    if (touch.timestamp < from) break;
    if (touch.timestamp > to) continue;
    const person = byPerson.get(touch.user_id) ?? { edits: 0, files: new Set<string>(), intent: null };
    person.edits += 1;
    person.files.add(touch.file_path);
    person.intent ??= touch.intent;
    byPerson.set(touch.user_id, person);
    files.add(touch.file_path);
    edits += 1;
  }

  // A repeated conflict spans first to last sighting; any part of it counts.
  const entries = log.timeline.filter((e) => e.timestamp <= to && e.lastSeen >= from);
  const count = (kind: TimelineKind) => entries.filter((e) => e.kind === kind).length;

  const plans = Object.values(log.plans)
    .filter((p) => inWindow(p.timestamp) && p.expires_at > context.nowSeconds && (p.summary || p.files.length > 0))
    .sort((a, b) => b.timestamp - a.timestamp)
    .map((p) => ({ user_id: p.user_id, summary: p.summary, files: p.files.map(normPath) }));

  if (edits === 0 && entries.length === 0 && plans.length === 0) return null;

  // At its cap the log drops the oldest first, which may reach into the window.
  const { touches, timeline } = log;
  const overflowed =
    (touches.length >= MAX_TOUCHES && touches[0].timestamp > from) ||
    (timeline.length >= MAX_TIMELINE && timeline[timeline.length - 1].timestamp > from);

  return {
    edits,
    files: files.size,
    held: count('block'),
    overlaps: count('conflict'),
    warned: count('warn'),
    collisions: collisionsIn(entries, context),
    people: [...byPerson.entries()]
      .map(([user_id, p]) => ({ user_id, edits: p.edits, files: [...p.files], intent: p.intent }))
      .sort((a, b) => b.edits - a.edits || a.user_id.localeCompare(b.user_id)),
    plans,
    partial: away.partial || overflowed,
  };
}

// --- wording ----------------------------------------------------------------

/** "login.ts, session.ts and 2 more" */
export function fileList(files: string[], max = 2): string {
  const shown = files.slice(0, max).map(baseName);
  const rest = files.length - shown.length;
  return rest > 0 ? `${shown.join(', ')} and ${rest} more` : names(shown);
}

/** The recap's one-line summary. */
export function recapSummary(recap: Recap): string {
  const parts: string[] = [];
  if (recap.edits > 0) {
    parts.push(
      `${plural(recap.people.length, 'agent')} made ${plural(recap.edits, 'edit')} in ${plural(recap.files, 'file')}.`,
    );
  }
  const collisions = [
    recap.held > 0 ? plural(recap.held, 'held edit') : '',
    recap.overlaps > 0 ? plural(recap.overlaps, 'overlap') : '',
    recap.warned > 0 ? plural(recap.warned, 'warning') : '',
  ].filter(Boolean);
  if (collisions.length > 0) parts.push(`${names(collisions)}.`);
  else if (recap.edits > 0) parts.push('Nothing collided.');
  return parts.join(' ') || `${plural(recap.plans.length, 'new plan')}.`;
}

export function collisionText(c: RecapCollision): string {
  const file = baseName(c.file_path);
  const times = c.count === 1 ? '' : c.count === 2 ? ' twice' : ` ${c.count} times`;
  if (c.kind === 'conflict') return `${names(c.users)} overlapped${times} on ${file}`;
  return c.kind === 'block'
    ? `${c.users[0]} was held${times} on ${file}`
    : `${c.users[0]} was warned${times} about ${file}`;
}

export function personText(p: RecapPerson): string {
  return `${p.user_id} made ${plural(p.edits, 'edit')} in ${fileList(p.files)}`;
}

export function planText(p: RecapPlan): string {
  if (p.files.length === 0) return `${p.user_id} has a new plan`;
  return `${p.user_id} plans to change ${fileList(p.files)}`;
}
