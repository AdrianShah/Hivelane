/**
 * "Conflict hotspots": the files where agents keep getting in each other's
 * way, how often, who, and what would stop it. A busy file with one agent in
 * it is no hotspot; the heat map shows those. Pure, so it is unit-tested.
 *
 * Counted are clashes, not alerts. One clash over a file often shows up as a
 * hold, its retries, an overlap and a warning to the other side: alerts on the
 * same file between the same people, each within CONFLICT_MERGE_SECONDS of the
 * one before, are one.
 *
 * The suggestions follow fixed rules over who edited what (suggest), and say
 * what they are based on. Without a clear pattern there is none.
 */
import { baseName, names, plural } from './headline.ts';
import type { RecapHistory } from './recapHistory.ts';
import { isVague, namedSymbols, sameSymbol } from './recapNearYou.ts';
import {
  CONFLICT_MERGE_SECONDS,
  MAX_TIMELINE,
  type SessionLog,
  type TimelineEntry,
  type TimelineKind,
  type Touch,
} from './sessionLog.ts';

/** One collision happens to everyone; a hotspot is where it keeps happening. */
export const MIN_CLASHES = 2;
/** Someone with this share of a file's edits is the one working on it. */
const OWNER_SHARE = 2 / 3;
/** Fewer edits than this say little about whose file it is. */
const MIN_EDITS_FOR_OWNER = 4;

export interface Clash {
  key: string;
  /** The most serious thing that came of it: a hold, else an overlap, else a warning. */
  kind: TimelineKind;
  /** Everyone in it. For a hold or a warning, whoever got it comes first. */
  users: string[];
  from: number;
  to: number;
  /** Why, as the relay put it; "" when it did not say. */
  reason: string;
}

export interface Hotspot {
  file: string;
  /** Newest first. */
  clashes: Clash[];
  held: number;
  overlapped: number;
  /** Clashes that never got past a warning, which is often a false alarm. */
  warned: number;
  /** Who clashed with whom, most often first. */
  pairs: { users: [string, string]; count: number }[];
  /** Functions edited in at least half of the clashes, at most two. */
  symbols: string[];
  suggestion: string | null;
}

const SEVERITY: Record<TimelineKind, number> = { block: 2, conflict: 1, warn: 0 };

interface OpenClash extends Clash {
  pairs: Set<string>;
}

function pairsOf(entry: TimelineEntry): string[] {
  const [first, ...rest] = entry.users;
  const pairs =
    entry.kind === 'conflict'
      ? entry.users.flatMap((a, i) => entry.users.slice(i + 1).map((b) => [a, b]))
      : rest.map((other) => [first, other]);
  return pairs.map((pair) => JSON.stringify(pair.sort()));
}

/** The same clash goes on when the same two people are in it, or the one person known to be. */
function sameClash(clash: OpenClash, entry: TimelineEntry): boolean {
  const shared = entry.users.filter((id) => clash.users.includes(id)).length;
  return (
    entry.timestamp - clash.to <= CONFLICT_MERGE_SECONDS &&
    shared >= Math.min(2, clash.users.length, entry.users.length)
  );
}

function clashesByFile(entries: TimelineEntry[]): Map<string, OpenClash[]> {
  const files = new Map<string, OpenClash[]>();
  for (const entry of [...entries].sort((a, b) => a.timestamp - b.timestamp)) {
    const clashes = files.get(entry.file_path) ?? [];
    files.set(entry.file_path, clashes);
    const reason = entry.decision?.reason ?? entry.conflict?.explanation ?? '';
    const open = clashes.findLast((clash) => sameClash(clash, entry));
    if (!open) {
      clashes.push({
        key: entry.key,
        kind: entry.kind,
        users: [...entry.users],
        from: entry.timestamp,
        to: entry.lastSeen,
        reason,
        pairs: new Set(pairsOf(entry)),
      });
      continue;
    }
    const worse = SEVERITY[entry.kind] > SEVERITY[open.kind];
    open.users = [...new Set(worse ? [...entry.users, ...open.users] : [...open.users, ...entry.users])];
    if (worse) {
      open.kind = entry.kind;
      open.reason = reason;
    }
    open.to = Math.max(open.to, entry.lastSeen);
    for (const pair of pairsOf(entry)) open.pairs.add(pair);
  }
  return files;
}

/** Most frequent first; ties by name, so the order does not flicker. */
function ranked(counts: Map<string, number>): [string, number][] {
  return [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

function tally(items: Iterable<string>): Map<string, number> {
  const counts = new Map<string, number>();
  for (const item of items) counts.set(item, (counts.get(item) ?? 0) + 1);
  return counts;
}

/** Functions that were being edited around at least half of the clashes. */
function commonSymbols(clashes: Clash[], touches: Touch[]): string[] {
  const perClash = clashes.flatMap(({ users, from, to }) => [
    ...new Set(
      touches
        .filter(
          (t) =>
            users.includes(t.user_id) &&
            t.timestamp >= from - CONFLICT_MERGE_SECONDS &&
            t.timestamp <= to + CONFLICT_MERGE_SECONDS,
        )
        .flatMap((t) => namedSymbols(t.symbols)),
    ),
  ]);
  return ranked(tally(perClash))
    .filter(([, count]) => count >= MIN_CLASHES && count >= clashes.length / 2)
    .slice(0, 2)
    .map(([symbol]) => symbol);
}

/** The functions someone edited in the file; null when some edits do not say. */
function placesOf(user: string, touches: Touch[]): string[] | null {
  const own = touches.filter((t) => t.user_id === user);
  if (own.length === 0 || own.some((t) => isVague(t.symbols))) return null;
  const places = ranked(tally(own.flatMap((t) => namedSymbols(t.symbols)))).map(([symbol]) => symbol);
  return places.length > 0 ? places : null;
}

/**
 * What would keep them apart, or null when nothing stands out: advice about
 * people needs them to be in at least half of the clashes.
 */
function suggest(file: string, clashes: Clash[], [pair]: Hotspot['pairs'], touches: Touch[]): string | null {
  const name = baseName(file);
  const inHalf = (count: number) => count >= MIN_CLASHES && count >= clashes.length / 2;
  const [top] = ranked(tally(touches.map((t) => t.user_id)));
  if (
    top &&
    inHalf(clashes.filter((c) => c.users.includes(top[0])).length) &&
    touches.length >= MIN_EDITS_FOR_OWNER &&
    top[1] / touches.length >= OWNER_SHARE
  ) {
    const share = top[1] === touches.length ? `all ${top[1]}` : `${top[1]} of its ${touches.length}`;
    return `Let ${top[0]} finish ${name} first: ${share} edits are theirs.`;
  }
  if (!pair || !inHalf(pair.count)) return null;
  const [a, b] = pair.users;
  const inA = placesOf(a, touches);
  const inB = placesOf(b, touches);
  if (!inA || !inB) return null;
  const shared = inA.find((mine) => inB.some((theirs) => sameSymbol(mine, theirs)));
  if (shared) return `${a} and ${b} both change ${shared}: do one after the other.`;
  // Two clashes are too few to restructure a file over.
  if (pair.count <= MIN_CLASHES) return null;
  return `Split ${name}: ${a} works on ${inA[0]}, ${b} on ${inB[0]}.`;
}

/**
 * Files with at least MIN_CLASHES clashes between `from` and `to`, worst
 * first. Several logs may cover the time (the tab's own and the relay's
 * history); what is in both counts once.
 */
export function findHotspots(logs: SessionLog[], from: number, to: number): Hotspot[] {
  const entries = new Map<string, TimelineEntry>();
  const touches = new Map<string, Touch>();
  for (const log of logs) {
    for (const entry of log.timeline) {
      if (entry.lastSeen >= from && entry.timestamp <= to) entries.set(entry.key, entry);
    }
    for (const touch of log.touches) {
      if (touch.timestamp < from || touch.timestamp > to) continue;
      touches.set(JSON.stringify([touch.user_id, touch.timestamp, touch.file_path]), touch);
    }
  }

  const spots: Hotspot[] = [];
  for (const [file, clashes] of clashesByFile([...entries.values()])) {
    if (clashes.length < MIN_CLASHES) continue;
    const inFile = [...touches.values()].filter((t) => t.file_path === file);
    const count = (kind: TimelineKind) => clashes.filter((c) => c.kind === kind).length;
    const pairs = ranked(tally(clashes.flatMap((c) => [...c.pairs]))).map(([pair, times]) => ({
      users: JSON.parse(pair) as [string, string],
      count: times,
    }));
    spots.push({
      file,
      clashes: clashes
        .map(({ key, kind, users, from: start, to: end, reason }) => ({ key, kind, users, from: start, to: end, reason }))
        .sort((a, b) => b.to - a.to),
      held: count('block'),
      overlapped: count('conflict'),
      warned: count('warn'),
      pairs,
      symbols: commonSymbols(clashes, inFile),
      suggestion: suggest(file, clashes, pairs, inFile),
    });
  }
  const serious = (spot: Hotspot) => spot.held + spot.overlapped;
  return spots.sort(
    (a, b) =>
      serious(b) - serious(a) ||
      b.clashes.length - a.clashes.length ||
      b.clashes[0].to - a.clashes[0].to ||
      a.file.localeCompare(b.file),
  );
}

// --- how far back -----------------------------------------------------------

/**
 * The logs to count from, and since when they hold everything. The tab's own
 * is complete since it connected (`liveSince`); a history helps only when it
 * was fetched after that, or there is a gap between the two.
 */
export function hotspotSource(
  live: SessionLog,
  liveSince: number,
  histories: (RecapHistory | null)[],
): { logs: SessionLog[]; since: number } {
  const since = (log: SessionLog, start: number) =>
    // At its cap a log has dropped its oldest entries.
    log.timeline.length >= MAX_TIMELINE ? Math.max(start, log.timeline[log.timeline.length - 1].timestamp) : start;
  const [best] = histories
    .filter((h) => h != null)
    .filter((h) => h.asOf >= liveSince)
    .map((h) => ({ log: h.log, since: since(h.log, h.reaches) }))
    .sort((a, b) => a.since - b.since);
  const own = since(live, liveSince);
  return best && best.since < own ? { logs: [best.log, live], since: best.since } : { logs: [live], since: own };
}

// --- wording ----------------------------------------------------------------

/** "ada and raj (6), ada and lin (3)" */
export function pairsText({ pairs }: Hotspot, max = 2): string {
  const rest = pairs.length - max;
  const shown = pairs.slice(0, max).map(({ users, count }) => `${names(users)} (${count})`);
  return [...shown, ...(rest > 0 ? [plural(rest, 'other pair')] : [])].join(', ');
}

/** "4 held, 3 overlapped, 2 only warned" */
export function outcomeText({ held, overlapped, warned }: Hotspot): string {
  return [
    held > 0 ? `${held} held` : '',
    overlapped > 0 ? `${overlapped} overlapped` : '',
    warned > 0 ? `${warned} only warned` : '',
  ]
    .filter(Boolean)
    .join(', ');
}

export function clashText({ kind, users }: Clash): string {
  if (kind === 'conflict') return `${names(users)} overlapped`;
  const [user, ...others] = users;
  const what = kind === 'block' ? `${user} was held` : `${user} was warned`;
  return others.length > 0 ? `${what}, with ${names(others)} in the file` : what;
}
