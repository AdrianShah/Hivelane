/**
 * "While you were away": what the room did while this dashboard's tab was in
 * the background or closed. Pure, so it is unit-tested: a small state machine
 * that decides which stretch of time counts as away, the choice between the
 * tab's own log and the relay's history for that stretch, and a view over the
 * chosen log. Nothing here talks to the relay (useAwayRecap.ts does).
 *
 * All times are relay seconds (serverClock.ts), like the log's own timestamps.
 */
import type { ConflictAlert, FeedEvent, PendingFile, Task } from '../types';
import { eventTime, sortEvents } from '../replay.ts';
import { hasSafeKeys } from '../safeKey.ts';
import { baseName, names, plural } from './headline.ts';
import { isMine } from './identity.ts';
import type { LastSeen } from './lastSeen.ts';
import { normPath } from './paths.ts';
import { landingText, readyForYou, taskChanges, taskText, type RecapTask } from './recapTasks.ts';
import { oneLine } from './taskReducer.ts';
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

export interface RecapCollision {
  key: string;
  kind: TimelineKind;
  /** Decisions: the person held or warned. Conflicts: everyone involved. */
  users: string[];
  /** Decisions: the people whose work caused it. */
  others: string[];
  /** Latest first. */
  files: string[];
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
  kind: TimelineKind | 'change' | 'elsewhere' | 'plan' | 'task';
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
  /** What was finished, landed, started, cancelled or added, in that order. */
  tasks: RecapTask[];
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
  /** Your unpushed changes. */
  unpushed: Pick<PendingFile, 'path' | 'symbols'>[];
  /** The room's tasks as they are now. */
  tasks: Record<string, Task>;
  nowSeconds: number;
}

const KIND_ORDER: Record<TimelineKind, number> = { block: 0, conflict: 1, warn: 2 };

function pairKey(file: string, users: string[]): string {
  return JSON.stringify([normPath(file), ...[...users].sort()]);
}

/** One per file and set of people, so what touches you can be told apart. */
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
      files: [normPath(entry.file_path)],
      count: (prior?.count ?? 0) + 1,
      timestamp: Math.max(prior?.timestamp ?? 0, entry.lastSeen),
      active: active || (prior?.active ?? false),
      // The log is newest first, so the first one seen is the latest.
      reason: prior ? prior.reason : (entry.decision?.reason ?? entry.conflict?.explanation ?? ''),
    });
  }
  return [...groups.values()].sort(byUrgency);
}

function byUrgency(a: RecapCollision, b: RecapCollision): number {
  return (
    Number(b.active) - Number(a.active) || KIND_ORDER[a.kind] - KIND_ORDER[b.kind] || b.timestamp - a.timestamp
  );
}

/**
 * The same people colliding in the same way over several files, as one line.
 * What is over stays apart from what is not. Takes and keeps byUrgency order.
 */
function mergeFiles(collisions: RecapCollision[]): RecapCollision[] {
  const merged = new Map<string, RecapCollision>();
  for (const c of collisions) {
    const key = JSON.stringify([c.kind, c.active, ...[...c.users].sort()]);
    const prior = merged.get(key);
    merged.set(
      key,
      prior
        ? {
            ...prior,
            others: [...new Set([...prior.others, ...c.others])],
            files: [...prior.files, ...c.files],
            count: prior.count + c.count,
            timestamp: Math.max(prior.timestamp, c.timestamp),
            // Each file has its own reason; one of them would mislead.
            reason: '',
          }
        : { ...c, key },
    );
  }
  return [...merged.values()];
}

/**
 * Lower is more pressing. What is not over comes first. Someone else's hold
 * that is over comes late: it kept their edit out of your way.
 */
const RANK = {
  active: 0,
  ready: 1,
  sameUnpushed: 2,
  same: 3,
  fileUnpushed: 4,
  file: 5,
  yourHold: 6,
  conflict: 7,
  warn: 8,
  elsewhereUnpushed: 9,
  elsewhere: 10,
  plan: 11,
  theirHold: 12,
};

function collisionRank(c: RecapCollision, me: string): number {
  if (c.active) return RANK.active;
  if (c.kind !== 'block') return RANK[c.kind];
  return isMine(c.users[0], me) ? RANK.yourHold : RANK.theirHold;
}

function affects(c: RecapCollision, me: string): boolean {
  return [...c.users, ...c.others].some((id) => isMine(id, me));
}

/** `Room` and `Room.join` are the same place: a class and a method in it. */
export function sameSymbol(a: string, b: string): boolean {
  return a === b || a.startsWith(`${b}.`) || b.startsWith(`${a}.`);
}

/**
 * Whether an edit says where in the file it was. Not known without names
 * (an unsupported language), nor for "<module>", which is any code outside a
 * definition.
 */
export function isVague(symbols: string[]): boolean {
  return symbols.length === 0 || symbols.includes('<module>');
}

/** "<imports>" is a known place, but changing imports too is no news. */
export function namedSymbols(symbols: string[]): string[] {
  return symbols.filter((name) => !name.startsWith('<'));
}

/** Where you worked in one file, each with the first time you did. */
interface YourFile {
  first: number;
  symbols: Map<string, number>;
  vague: number;
  unpushed: boolean;
}

function yourFiles(log: SessionLog, me: string, unpushed: RecapContext['unpushed']): Map<string, YourFile> {
  const files = new Map<string, YourFile>();
  const add = (path: string, at: number, symbols: string[], pending: boolean) => {
    const file = files.get(path) ?? { first: at, symbols: new Map(), vague: Infinity, unpushed: false };
    file.first = Math.min(file.first, at);
    file.unpushed ||= pending;
    if (isVague(symbols)) file.vague = Math.min(file.vague, at);
    for (const name of namedSymbols(symbols)) file.symbols.set(name, Math.min(file.symbols.get(name) ?? at, at));
    files.set(path, file);
  };
  // Unpushed work counts whenever it was done.
  for (const file of unpushed) add(normPath(file.path), -Infinity, file.symbols ?? [], true);
  for (const touch of log.touches) {
    if (isMine(touch.user_id, me)) add(touch.file_path, touch.timestamp, touch.symbols, false);
  }
  return files;
}

/** How close someone's change came to your work in the file. */
type Closeness = 'same' | 'file' | 'elsewhere';
const CLOSENESS: Closeness[] = ['same', 'file', 'elsewhere'];

function closeness(touch: Touch, yours: YourFile): { how: Closeness; symbols: string[] } {
  const symbols = namedSymbols(touch.symbols).filter((theirs) =>
    [...yours.symbols].some(([mine, at]) => at < touch.timestamp && sameSymbol(mine, theirs)),
  );
  if (symbols.length > 0) return { how: 'same', symbols };
  return { how: isVague(touch.symbols) || yours.vague < touch.timestamp ? 'file' : 'elsewhere', symbols };
}

interface Change {
  user: string;
  how: Closeness;
  unpushed: boolean;
  files: string[];
  symbols: string[];
  timestamp: number;
}

/** Others' changes in your files, one per person and closeness, latest first. */
function changesNearYou(
  log: SessionLog,
  { from, to }: AwayWindow,
  me: string,
  yours: Map<string, YourFile>,
  told: Set<string>,
): Change[] {
  const perFile = new Map<string, Change>();
  for (let i = log.touches.length - 1; i >= 0 && log.touches[i].timestamp >= from; i -= 1) {
    const touch = log.touches[i];
    const { user_id: user, file_path: file, timestamp } = touch;
    const key = JSON.stringify([user, file]);
    const mine = yours.get(file);
    if (!mine || mine.first >= timestamp || timestamp > to || isMine(user, me) || told.has(key)) continue;
    const { how, symbols } = closeness(touch, mine);
    const prior = perFile.get(key);
    if (!prior) {
      perFile.set(key, { user, how, unpushed: mine.unpushed, files: [file], symbols, timestamp });
      continue;
    }
    // Several edits to the file: the closest one decides.
    if (CLOSENESS.indexOf(how) < CLOSENESS.indexOf(prior.how)) prior.how = how;
    prior.symbols = [...new Set([...prior.symbols, ...symbols])];
  }
  const changes = new Map<string, Change>();
  for (const c of perFile.values()) {
    const key = JSON.stringify([c.user, c.how, c.unpushed]);
    const prior = changes.get(key);
    if (!prior) changes.set(key, c);
    else {
      prior.files.push(...c.files);
      prior.symbols = [...new Set([...prior.symbols, ...c.symbols])];
    }
  }
  return [...changes.values()];
}

function changeText({ user, how, unpushed, files, symbols }: Change): string {
  const yours = unpushed ? 'where you have unpushed changes' : 'which you edited earlier';
  if (how === 'elsewhere') return `${user} changed other parts of ${fileList(files)}, ${yours}`;
  if (how === 'file') return `${user} changed ${fileList(files)}, ${yours}`;
  return `${user} changed ${someOf(symbols)}${files.length === 1 ? ` in ${fileList(files)}` : ''}, ${yours}`;
}

function forYou(
  log: SessionLog,
  away: AwayWindow,
  { me, unpushed, tasks }: RecapContext,
  collisions: RecapCollision[],
  plans: RecapPlan[],
  taskList: RecapTask[],
): RecapForYou[] {
  const { to } = away;
  const yours = yourFiles(log, me, unpushed);
  // A collision over a file already says that the other person was in it. Not
  // so a hold that is over: they may have made the edit since.
  const told = new Set(
    collisions
      .filter((c) => c.active || c.kind !== 'block')
      .flatMap((c) => [...c.users, ...c.others].flatMap((user) => c.files.map((file) => JSON.stringify([user, file])))),
  );

  const items: (RecapForYou & { rank: number })[] = [
    ...mergeFiles(collisions).map((c) => ({
      key: c.key,
      kind: c.kind,
      text: yourCollisionText(c, me),
      active: c.active,
      still: stillText(c, me),
      timestamp: c.timestamp,
      detail: collisionDetail(c),
      rank: collisionRank(c, me),
    })),
    ...changesNearYou(log, away, me, yours, told).map((c) => ({
      key: `change|${JSON.stringify([c.user, c.how, c.unpushed])}`,
      kind: c.how === 'elsewhere' ? ('elsewhere' as const) : ('change' as const),
      text: changeText(c),
      active: false,
      still: '',
      timestamp: c.timestamp,
      detail: { users: [c.user], files: c.files, until: to },
      rank: RANK[c.unpushed ? (`${c.how}Unpushed` as const) : c.how],
    })),
    ...readyForYou(tasks, taskList, me).map(({ task, at }) => ({
      key: `ready|${task.task_id}`,
      kind: 'task' as const,
      text: `${task.task_id} is ready for you${task.title ? `: ${oneLine(task.title, 120)}` : ''}`,
      active: false,
      still: '',
      timestamp: at,
      detail: { users: [], files: [], until: to },
      rank: RANK.ready,
    })),
    ...plans.map((p) => {
      const files = p.files.filter((file) => yours.has(file));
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

  const tasks = taskChanges(context.tasks, from, to);
  if (edits === 0 && entries.length === 0 && plans.length === 0 && tasks.length === 0) return null;

  const collisions = collisionsIn(entries, context);
  const { me } = context;
  const yours = me
    ? forYou(
        log,
        away,
        context,
        collisions.filter((c) => affects(c, me)),
        plans.filter((p) => !isMine(p.user_id, me)),
        tasks,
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
    tasks,
    collisions: mergeFiles(me ? collisions.filter((c) => !affects(c, me)) : collisions),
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
    files: c.files,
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

function someOf(items: string[], max = 2): string {
  const rest = items.length - max;
  return rest > 0 ? `${items.slice(0, max).join(', ')} and ${rest} more` : names(items);
}

/** "login.ts, session.ts and 2 more" */
export function fileList(files: string[], max = 2): string {
  return someOf(files.map(baseName), max);
}

/** What to look up for a task: the files it names, in any lane of its claimer. */
export function taskDetail({ task, at }: RecapTask, log: SessionLog): RecapDetail {
  const { claimer } = task;
  return {
    users: claimer ? Object.keys(log.agents).filter((id) => isMine(id, claimer)) : [],
    files: claimer ? task.files.map(normPath) : [],
    until: at,
  };
}

/** The recap's one-line summary. */
export function recapSummary(recap: Recap): string {
  const parts: string[] = [];
  const finished = recap.tasks.filter((t) => t.kind === 'finished').length;
  if (finished > 0) parts.push(`${plural(finished, 'task')} finished.`);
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
  if (parts.length > 0) return parts.join(' ');
  return recap.tasks.length > 0 ? 'No edits, but the task list changed.' : `${plural(recap.plans.length, 'new plan')}.`;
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
  const files = fileList(c.files);
  const edit = `${c.files.length > 1 ? 'edits' : 'edit'} to ${files}`;
  const times = timesText(c.count);
  if (c.kind === 'conflict') {
    const others = c.users.filter((id) => !isMine(id, me));
    return others.length === 0
      ? `Your agents ${names(c.users)} overlapped${times} on ${files}`
      : `${names(['You', ...others])} overlapped${times} on ${files}`;
  }
  const [user] = c.users;
  if (isMine(user, me)) {
    return c.kind === 'block'
      ? `Your ${edit} ${c.files.length > 1 ? 'were' : 'was'} held${times}${c.others.length > 0 ? ` by ${names(c.others)}` : ''}`
      : `You were warned${times} about ${files}`;
  }
  if (c.kind === 'warn') return `${user} was warned${times} about ${files}, which you were working on`;
  return c.active ? `${user} is waiting for your ${edit}` : `${user} was held${times} by your ${edit}`;
}

export function collisionText(c: RecapCollision): string {
  const file = fileList(c.files);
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

/**
 * The recap as plain text for a chat. Build it without `me`: whoever reads it
 * there is not "you". It leaves out the room code, which lets people in.
 */
export function recapText(recap: Recap, title: string): string {
  const note = (text: string | null) => (text?.trim() ? `: ${oneLine(text.replace(/\s+/g, ' '), MAX_COPIED_NOTE)}` : '');
  const section = (heading: string, lines: string[]) =>
    lines.length > 0 ? ['', heading, ...lines.map((line) => `- ${line}`)] : [];
  const rest = recap.collisions.length - MAX_COPIED_COLLISIONS;
  return [
    title,
    recapSummary(recap),
    ...section(
      'Tasks',
      recap.tasks.map((t) => {
        const landing = landingText(t);
        return `${taskText(t)}${landing ? ` (${landing})` : ''}`;
      }),
    ),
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
