/**
 * The "Collisions prevented" card's numbers: each member's outcome ledger
 * (outcome_ledger_update, docs/outcomes.md), latest per member and repo,
 * summed across the room. The labels come from each member's own git
 * history and votes, so the totals only cover members whose daemon shares
 * its ledger (never in an e2e room).
 */
import type { DecisionScope, LedgerCounts, OutcomeLedgerUpdate } from '../types';

export type LedgerMap = Record<string, OutcomeLedgerUpdate>;

/** At most this many (member, repo) ledgers kept; the oldest go first. */
export const MAX_LEDGERS = 256;

const FIELDS = [
  'warnings',
  'blocks',
  'likely_prevented',
  'conflicts_anyway',
  'false_alarms',
  'false_alarms_voted',
  'unlabelled',
  'quieted',
] as const;

export type LedgerField = (typeof FIELDS)[number];

export interface LedgerTotals extends Record<LedgerField, number> {
  members: number;
  since: number;
  byScope: { scope: DecisionScope; issued: number; conflicts: number; false_alarms: number }[];
}

function count(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

export function ledgerKey(update: OutcomeLedgerUpdate): string {
  return `${update.user_id}\u0000${update.repo_id ?? ''}`;
}

/** prev with update as its member's latest ledger for the repo. */
export function applyLedgerUpdate(prev: LedgerMap, update: OutcomeLedgerUpdate): LedgerMap {
  if (typeof update.user_id !== 'string' || !update.user_id) return prev;
  const key = ledgerKey(update);
  const prior = prev[key];
  if (prior && prior.timestamp > update.timestamp) return prev;
  const entries = Object.entries(prev).filter(([k]) => k !== key);
  entries.push([key, update]);
  return Object.fromEntries(entries.slice(-MAX_LEDGERS));
}

export function sumLedgers(map: LedgerMap): LedgerTotals {
  const totals: LedgerTotals = {
    warnings: 0,
    blocks: 0,
    likely_prevented: 0,
    conflicts_anyway: 0,
    false_alarms: 0,
    false_alarms_voted: 0,
    unlabelled: 0,
    quieted: 0,
    members: 0,
    since: 0,
    byScope: [],
  };
  const members = new Set<string>();
  const scopes = new Map<DecisionScope, { issued: number; conflicts: number; false_alarms: number }>();
  for (const update of Object.values(map)) {
    const counts: LedgerCounts = update.counts ?? {};
    members.add(update.user_id);
    for (const field of FIELDS) totals[field] += count(counts[field]);
    const since = count(counts.since);
    if (since && (!totals.since || since < totals.since)) totals.since = since;
    for (const row of counts.by_scope ?? []) {
      const acc = scopes.get(row.scope) ?? { issued: 0, conflicts: 0, false_alarms: 0 };
      acc.issued += count(row.issued);
      acc.conflicts += count(row.conflicts);
      acc.false_alarms += count(row.false_alarms);
      scopes.set(row.scope, acc);
    }
  }
  totals.members = members.size;
  totals.byScope = [...scopes.entries()]
    .map(([scope, v]) => ({ scope, ...v }))
    .sort((a, b) => b.issued - a.issued);
  return totals;
}

/** Of the labelled warnings and blocks, the share that were real (0..1), or null. */
export function realShare(totals: LedgerTotals): number | null {
  const real = totals.likely_prevented + totals.conflicts_anyway;
  const labelled = real + totals.false_alarms;
  return labelled ? real / labelled : null;
}
