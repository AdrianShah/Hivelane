/**
 * Shared exploration counters (see src/dashboard/exploration.ts).
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyExplorationUpdate, explorationTotals, formatTokens } from '../../src/dashboard/exploration.ts';
import type { ExplorationUpdate } from '../../src/types.ts';

function update(user_id: string, repo_id: string, stats?: ExplorationUpdate['stats']): ExplorationUpdate {
  return { type: 'exploration_update', user_id, repo_id, stats, timestamp: 1 };
}

test('the latest counters per member and repo are summed', () => {
  let counters = {};
  counters = applyExplorationUpdate(counters, update('ana', 'r1', { notes: 2, reads_avoided: 1, tokens_saved: 900 }));
  counters = applyExplorationUpdate(counters, update('ana', 'r1', { notes: 3, reads_avoided: 2, tokens_saved: 1500 }));
  counters = applyExplorationUpdate(counters, update('bob', 'r1', { notes: 1, reads_avoided: 1, tokens_saved: 400, duplicate_reads: 4 }));
  assert.deepEqual(explorationTotals(counters), { notes: 4, duplicateReads: 4, readsAvoided: 3, tokensSaved: 1900 });
});

test('an update without stats, or with junk numbers, changes nothing', () => {
  const counters = applyExplorationUpdate({}, update('ana', 'r1', { notes: 1 }));
  assert.equal(applyExplorationUpdate(counters, update('ana', 'r1')), counters);
  const junk = applyExplorationUpdate({}, update('eve', 'r1', { notes: -5, reads_avoided: Number.NaN }));
  assert.deepEqual(explorationTotals(junk), { notes: 0, duplicateReads: 0, readsAvoided: 0, tokensSaved: 0 });
});

test('token counts are shown compactly', () => {
  assert.equal(formatTokens(950), '950');
  assert.equal(formatTokens(12_400), '12k');
  assert.equal(formatTokens(1_250_000), '1.3M');
});
