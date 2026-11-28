/**
 * Shared exploration memory, dashboard side: the value counters each member's
 * daemon reports on its exploration_update frames (hivelane/exploration.py).
 *
 * The daemons do the measuring; the dashboard only sums the latest counters
 * per (member, repo). reads_avoided and tokens_saved are the daemons'
 * conservative estimates (capped per note, net of what the notes cost); the
 * card says "about" for that reason.
 */
import type { ExplorationStats, ExplorationUpdate } from '../types.ts';

export type ExplorationCounters = Record<string, ExplorationStats>;

export interface ExplorationTotals {
  notes: number;
  duplicateReads: number;
  readsAvoided: number;
  tokensSaved: number;
}

function counter(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/** counters with update's stats recorded (an update without stats changes nothing). */
export function applyExplorationUpdate(counters: ExplorationCounters, update: ExplorationUpdate): ExplorationCounters {
  if (!update.stats) return counters;
  const key = `${update.user_id}\u0000${update.repo_id ?? ''}`;
  return { ...counters, [key]: update.stats };
}

export function explorationTotals(counters: ExplorationCounters): ExplorationTotals {
  const totals: ExplorationTotals = { notes: 0, duplicateReads: 0, readsAvoided: 0, tokensSaved: 0 };
  for (const stats of Object.values(counters)) {
    totals.notes += counter(stats.notes);
    totals.duplicateReads += counter(stats.duplicate_reads);
    totals.readsAvoided += counter(stats.reads_avoided);
    totals.tokensSaved += counter(stats.tokens_saved);
  }
  return totals;
}

/** 950 -> "950", 12_400 -> "12k", 1_250_000 -> "1.3M". */
export function formatTokens(tokens: number): string {
  if (tokens < 1000) return String(tokens);
  if (tokens < 1_000_000) return `${Math.round(tokens / 1000)}k`;
  return `${(tokens / 1_000_000).toFixed(1)}M`;
}
