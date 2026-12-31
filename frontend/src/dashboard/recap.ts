/**
 * "While you were away": what the room did in a stretch of time, and which of
 * it matters most to you. A pure view over a session log, so it is unit-tested.
 * Nothing here talks to the relay (useAwayRecap.ts does). Its neighbours:
 *
 *   away.ts          which stretch of time counts as away
 *   recapHistory.ts  which log to read: the tab's own or the relay's history
 *   recapNearYou.ts  how close others' edits came to yours
 *   recapTasks.ts    what happened to the room's tasks
 *   recapText.ts     the wording
 *   recapTypes.ts    the shapes they share
 */
import type { AwayWindow } from './away.ts';
import { isMine } from './identity.ts';
import { normPath } from './paths.ts';
import { changesNearYou, yourFiles } from './recapNearYou.ts';
import { readyForYou, taskChanges, type RecapTask } from './recapTasks.ts';
import { changeText, fileList, stillText, yourCollisionText } from './recapText.ts';
import type {
  Recap,
  RecapCollision,
  RecapContext,
  RecapDetail,
  RecapForYou,
  RecapPlan,
} from './recapTypes.ts';
import { oneLine } from './taskReducer.ts';
import {
  CONFLICT_MERGE_SECONDS,
  MAX_TIMELINE,
  MAX_TOUCHES,
  diffFor,
  type SessionLog,
  type TimelineEntry,
  type TimelineKind,
  type Touch,
} from './sessionLog.ts';

// Imported from here before the split; new code takes them from their own module.
export {
  clipRange,
  rangeWindow,
  reduceAway,
  restoreAway,
  type AwayAction,
  type AwayState,
  type AwayWindow,
  type RecapRange,
} from './away.ts';
export { HISTORY_LEAD_SECONDS, foldHistory, recapSource, type RecapHistory } from './recapHistory.ts';
export { isVague, namedSymbols, sameSymbol } from './recapNearYou.ts';
export { collisionText, personText, planText, recapSummary, recapText, stillText } from './recapText.ts';
export type { RecapDetail, RecapForYou } from './recapTypes.ts';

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

/** What to look up for a task: the files it names, in any lane of its claimer. */
export function taskDetail({ task, at }: RecapTask, log: SessionLog): RecapDetail {
  const { claimer } = task;
  return {
    users: claimer ? Object.keys(log.agents).filter((id) => isMine(id, claimer)) : [],
    files: claimer ? task.files.map(normPath) : [],
    until: at,
  };
}
