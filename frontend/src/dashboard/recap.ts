/**
 * "While you were away": what the room did while this dashboard's tab was in
 * the background or closed. Pure, so it is unit-tested: a small state machine
 * that decides which stretch of time counts as away, the choice between the
 * tab's own log and the relay's history for that stretch, and a view over the
 * chosen log. Nothing here talks to the relay (useAwayRecap.ts does).
 *
 * All times are relay seconds (serverClock.ts), like the log's own timestamps.
 */
import type { ConflictAlert, FeedEvent } from '../types';
import { eventTime, sortEvents } from '../replay.ts';
import { hasSafeKeys } from '../safeKey.ts';
import { baseName, names, plural } from './headline.ts';
import { isMine } from './identity.ts';
import type { LastSeen } from './lastSeen.ts';
import { normPath } from './paths.ts';
import {
  CONFLICT_MERGE_SECONDS,
  MAX_TIMELINE,
  MAX_TOUCHES,
  createSessionLog,
  diffFor,
  reduceSessionLog,
  type SessionLog,
  type TimelineEntry,
  type TimelineKind,
  type Touch,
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
}

/**
 * Kept apart from the live log on purpose: hours-old holds and edits would
 * otherwise turn up in this session's counts and lane states.
 */
export function foldHistory(events: readonly FeedEvent[], { from, to }: AwayWindow): RecapHistory {
  const safe = events.filter((e) => hasSafeKeys(e as { user_id?: unknown; decision_id?: unknown }));
  return {
    from,
    to,
    log: sortEvents(safe).reduce<SessionLog>(reduceSessionLog, createSessionLog()),
    complete: events.some(
      (e) => STAMPED_ON_BROADCAST.has(e.type) && (eventTime(e) ?? Number.POSITIVE_INFINITY) <= from,
    ),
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

export interface RecapCollision {
  key: string;
  kind: TimelineKind;
  /** Decisions: the person held or warned. Conflicts: everyone involved. */
  users: string[];
  /** Decisions: the people whose work caused it. */
  others: string[];
  file_path: string;
  count: number;
  /** Latest sighting while away. */
  timestamp: number;
  /** Still held, or still overlapping, right now. */
  active: boolean;
  /** Why, as the relay last put it; "" when it did not say. */
  reason: string;
}

/** What to look up for one line of the recap. */
export interface RecapDetail {
  /** Whose edits. */
  users: string[];
  /** Full paths. */
  files: string[];
  /** The latest edit up to this moment is the one meant. */
  until: number;
  reason?: string;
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

/** Something that touches your own work. */
export interface RecapForYou {
  key: string;
  kind: TimelineKind | 'change' | 'plan';
  text: string;
  /** Still held, or still overlapping, right now. */
  active: boolean;
  /** How to say so, "" when `text` already does. */
  still: string;
  /** Null for a plan, which is not an event to date. */
  timestamp: number | null;
  detail: RecapDetail;
}

export interface Recap {
  edits: number;
  files: number;
  held: number;
  overlaps: number;
  warned: number;
  /** What touches your work, most pressing first; null when we do not know who you are. */
  forYou: RecapForYou[] | null;
  /** The others. Still active first, then holds, overlaps and warnings, newest first. */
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
  /** Everyone's latest intent, for those who stated it before the log begins. */
  intents: SessionLog['intents'];
  /** Your name in the room; "" when unknown. */
  me: string;
  /** Files you have unpushed changes in. */
  unpushed: string[];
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
    const others = entry.kind === 'conflict' ? [] : entry.users.slice(1);
    groups.set(key, {
      key,
      kind: entry.kind,
      users,
      others: [...new Set([...(prior?.others ?? []), ...others])],
      file_path: entry.file_path,
      count: (prior?.count ?? 0) + 1,
      timestamp: Math.max(prior?.timestamp ?? 0, entry.lastSeen),
      active: active || (prior?.active ?? false),
      // The log is newest first, so the first one seen is the latest.
      reason: prior ? prior.reason : (entry.decision?.reason ?? entry.conflict?.explanation ?? ''),
    });
  }
  return [...groups.values()].sort(
    (a, b) =>
      Number(b.active) - Number(a.active) ||
      KIND_ORDER[a.kind] - KIND_ORDER[b.kind] ||
      b.timestamp - a.timestamp,
  );
}

/**
 * Lower is more pressing. What is not over comes first. Someone else's hold
 * that is over comes late: it kept their edit out of your way.
 */
const RANK = { active: 0, unpushed: 1, change: 2, yourHold: 3, conflict: 4, warn: 5, plan: 6, theirHold: 7 };

function collisionRank(c: RecapCollision, me: string): number {
  if (c.active) return RANK.active;
  if (c.kind !== 'block') return RANK[c.kind];
  return isMine(c.users[0], me) ? RANK.yourHold : RANK.theirHold;
}

function affects(c: RecapCollision, me: string): boolean {
  return [...c.users, ...c.others].some((id) => isMine(id, me));
}

function forYou(
  log: SessionLog,
  { from, to }: AwayWindow,
  { me, unpushed }: RecapContext,
  collisions: RecapCollision[],
  plans: RecapPlan[],
): RecapForYou[] {
  const pending = new Set(unpushed.map(normPath));
  /** File -> when you first edited it, as far back as the log goes. */
  const edited = new Map<string, number>();
  for (const touch of log.touches) {
    if (isMine(touch.user_id, me) && !edited.has(touch.file_path)) edited.set(touch.file_path, touch.timestamp);
  }
  // A collision over a file already says that the other person was in it. Not
  // so a hold that is over: they may have made the edit since.
  const told = new Set(
    collisions.filter((c) => c.active || c.kind !== 'block').flatMap((c) => [...c.users, ...c.others].map((user) => JSON.stringify([user, c.file_path]))),
  );

  const changes = new Map<string, { user: string; pending: boolean; files: Set<string>; timestamp: number }>();
  for (let i = log.touches.length - 1; i >= 0 && log.touches[i].timestamp >= from; i -= 1) {
    const { user_id: user, file_path: file, timestamp } = log.touches[i];
    if (timestamp > to || isMine(user, me) || told.has(JSON.stringify([user, file]))) continue;
    const isPending = pending.has(file);
    if (!isPending && !((edited.get(file) ?? Number.POSITIVE_INFINITY) < timestamp)) continue;
    const key = JSON.stringify([user, isPending]);
    const change = changes.get(key) ?? { user, pending: isPending, files: new Set<string>(), timestamp };
    change.files.add(file);
    changes.set(key, change);
  }

  const items: (RecapForYou & { rank: number })[] = [
    ...collisions.map((c) => ({
      key: c.key,
      kind: c.kind,
      text: yourCollisionText(c, me),
      active: c.active,
      still: stillText(c, me),
      timestamp: c.timestamp,
      detail: collisionDetail(c),
      rank: collisionRank(c, me),
    })),
    ...[...changes.entries()].map(([key, c]) => ({
      key: `change|${key}`,
      kind: 'change' as const,
      text: `${c.user} changed ${fileList([...c.files])}, ${c.pending ? 'where you have unpushed changes' : 'which you edited earlier'}`,
      active: false,
      still: '',
      timestamp: c.timestamp,
      detail: { users: [c.user], files: [...c.files], until: to },
      rank: c.pending ? RANK.unpushed : RANK.change,
    })),
    ...plans.map((p) => {
      const files = p.files.filter((file) => pending.has(file) || edited.has(file));
      return {
        key: `plan|${p.user_id}`,
        kind: 'plan' as const,
        text: `${p.user_id} plans to change ${fileList(files)}, which you worked on`,
        active: false,
        still: '',
        timestamp: null,
        detail: { users: [p.user_id], files, until: to },
        rank: RANK.plan,
      };
    }).filter((p) => p.detail.files.length > 0),
  ];
  return items
    .sort((a, b) => a.rank - b.rank || (b.timestamp ?? 0) - (a.timestamp ?? 0))
    .map(({ key, kind, text, active, still, timestamp, detail }) => ({ key, kind, text, active, still, timestamp, detail }));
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

  for (const [user, person] of byPerson) {
    const latest = context.intents[user];
    if (person.intent == null && latest && latest.timestamp <= to) person.intent = latest.prompt;
  }

  // A repeated conflict spans first to last sighting; any part of it counts.
  const entries = log.timeline.filter((e) => e.timestamp <= to && e.lastSeen >= from);
  const count = (kind: TimelineKind) => entries.filter((e) => e.kind === kind).length;

  const plans = Object.values(log.plans)
    .filter((p) => inWindow(p.timestamp) && p.expires_at > context.nowSeconds && (p.summary || p.files.length > 0))
    .sort((a, b) => b.timestamp - a.timestamp)
    .map((p) => ({ user_id: p.user_id, summary: p.summary, files: p.files.map(normPath) }));

  if (edits === 0 && entries.length === 0 && plans.length === 0) return null;

  const collisions = collisionsIn(entries, context);
  const { me } = context;
  const yours = me
    ? forYou(
        log,
        away,
        context,
        collisions.filter((c) => affects(c, me)),
        plans.filter((p) => !isMine(p.user_id, me)),
      )
    : null;
  const told = new Set(yours?.map((item) => item.key));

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
    forYou: yours,
    collisions: collisions.filter((c) => !told.has(c.key)),
    people: [...byPerson.entries()]
      .map(([user_id, p]) => ({ user_id, edits: p.edits, files: [...p.files], intent: p.intent }))
      .sort((a, b) => b.edits - a.edits || a.user_id.localeCompare(b.user_id)),
    plans: plans.filter((p) => !told.has(`plan|${p.user_id}`)),
    partial: away.partial || overflowed,
  };
}

// --- details ----------------------------------------------------------------

/** Both sides of a collision, including the edit its requester went on to make. */
export function collisionDetail(c: RecapCollision): RecapDetail {
  return {
    users: [...c.users, ...c.others],
    files: [c.file_path],
    until: c.timestamp + CONFLICT_MERGE_SECONDS,
    reason: c.reason,
  };
}

/** Each person's latest edit to each of the files, files in the order given. */
export function editsBehind(log: SessionLog, { users, files, until }: RecapDetail): Touch[] {
  return files.flatMap((file) =>
    users.map((user) => diffFor(log, user, file, until, 0)).filter((touch) => touch != null),
  );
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

function timesText(count: number): string {
  return count === 1 ? '' : count === 2 ? ' twice' : ` ${count} times`;
}

/** What to add for a collision that is not over. */
export function stillText(c: RecapCollision, me = ''): string {
  if (!c.active) return '';
  if (c.kind === 'conflict') return 'still overlapping';
  // "sam is waiting for your edit" says it already.
  return !me || isMine(c.users[0], me) ? 'still held' : '';
}

/** A collision that involves you, told from your side. */
function yourCollisionText(c: RecapCollision, me: string): string {
  const file = baseName(c.file_path);
  const times = timesText(c.count);
  if (c.kind === 'conflict') {
    const others = c.users.filter((id) => !isMine(id, me));
    return others.length === 0
      ? `Your agents ${names(c.users)} overlapped${times} on ${file}`
      : `${names(['You', ...others])} overlapped${times} on ${file}`;
  }
  const [user] = c.users;
  if (isMine(user, me)) {
    return c.kind === 'block'
      ? `Your edit to ${file} was held${times}${c.others.length > 0 ? ` by ${names(c.others)}` : ''}`
      : `You were warned${times} about ${file}`;
  }
  if (c.kind === 'warn') return `${user} was warned${times} about ${file}, which you were working on`;
  return c.active ? `${user} is waiting for your edit to ${file}` : `${user} was held${times} by your edit to ${file}`;
}

export function collisionText(c: RecapCollision): string {
  const file = baseName(c.file_path);
  const times = timesText(c.count);
  if (c.kind === 'conflict') return `${names(c.users)} overlapped${times} on ${file}`;
  return c.kind === 'block'
    ? `${c.users[0]} was held${times} on ${file}`
    : `${c.users[0]} was warned${times} about ${file}`;
}

export function personText(p: RecapPerson, me = ''): string {
  const who = p.user_id === me ? 'You' : isMine(p.user_id, me) ? `You (${p.user_id})` : p.user_id;
  return `${who} made ${plural(p.edits, 'edit')} in ${fileList(p.files)}`;
}

export function planText(p: RecapPlan): string {
  if (p.files.length === 0) return `${p.user_id} has a new plan`;
  return `${p.user_id} plans to change ${fileList(p.files)}`;
}

/** Collisions listed in the copied text; the summary line counts them all. */
const MAX_COPIED_COLLISIONS = 5;
/** An agent's prompt can be pages long. */
const MAX_COPIED_NOTE = 120;

function oneLine(text: string): string {
  const line = text.replace(/\s+/g, ' ').trim();
  return line.length > MAX_COPIED_NOTE ? `${line.slice(0, MAX_COPIED_NOTE - 1).trimEnd()}…` : line;
}

/**
 * The recap as plain text for a chat. Build it without `me`: whoever reads it
 * there is not "you". It leaves out the room code, which lets people in.
 */
export function recapText(recap: Recap, title: string): string {
  const note = (text: string | null) => (text?.trim() ? `: ${oneLine(text)}` : '');
  const section = (heading: string, lines: string[]) =>
    lines.length > 0 ? ['', heading, ...lines.map((line) => `- ${line}`)] : [];
  const rest = recap.collisions.length - MAX_COPIED_COLLISIONS;
  return [
    title,
    recapSummary(recap),
    ...section(
      'Who did what',
      recap.people.map((p) => `${personText(p)}${note(p.intent)}`),
    ),
    ...section('Collisions', [
      ...recap.collisions
        .slice(0, MAX_COPIED_COLLISIONS)
        .map((c) => `${collisionText(c)}${c.active ? ` (${stillText(c)})` : ''}`),
      ...(rest > 0 ? [`${rest} more`] : []),
    ]),
    ...section(
      'Coming up',
      recap.plans.map((p) => `${planText(p)}${note(p.summary)}`),
    ),
    ...(recap.partial ? ['', 'This may be incomplete.'] : []),
  ].join('\n');
}
