/**
 * The outcome ledger card's sums (src/dashboard/ledger.ts).
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MAX_LEDGERS, applyLedgerUpdate, realShare, sumLedgers, type LedgerMap } from '../../src/dashboard/ledger.ts';
import type { OutcomeLedgerUpdate } from '../../src/types.ts';

function update(user: string, repo: string, t: number, counts: OutcomeLedgerUpdate['counts']): OutcomeLedgerUpdate {
  return { type: 'outcome_ledger_update', user_id: user, repo_id: repo, timestamp: t, counts };
}

test('the latest ledger per member and repo replaces the earlier one', () => {
  let map: LedgerMap = {};
  map = applyLedgerUpdate(map, update('ada', 'r1', 10, { warnings: 3 }));
  map = applyLedgerUpdate(map, update('ada', 'r1', 20, { warnings: 5 }));
  map = applyLedgerUpdate(map, update('ada', 'r1', 15, { warnings: 99 })); // older: ignored
  assert.equal(sumLedgers(map).warnings, 5);
});

test('ledgers sum across members and repos, scopes merge', () => {
  let map: LedgerMap = {};
  map = applyLedgerUpdate(map, update('ada', 'r1', 1, {
    warnings: 4, likely_prevented: 1, false_alarms: 2, since: 500,
    by_scope: [{ scope: 'symbol', issued: 4, conflicts: 1, false_alarms: 2 }],
  }));
  map = applyLedgerUpdate(map, update('raj', 'r1', 1, {
    warnings: 2, blocks: 1, conflicts_anyway: 1, since: 300,
    by_scope: [{ scope: 'symbol', issued: 2, conflicts: 1, false_alarms: 0 }],
  }));
  const totals = sumLedgers(map);
  assert.equal(totals.members, 2);
  assert.equal(totals.warnings, 6);
  assert.equal(totals.blocks, 1);
  assert.equal(totals.since, 300);
  assert.deepEqual(totals.byScope, [{ scope: 'symbol', issued: 6, conflicts: 2, false_alarms: 2 }]);
  assert.equal(realShare(totals), 0.5);
});

test('junk counts are ignored, and the map is bounded', () => {
  let map: LedgerMap = {};
  map = applyLedgerUpdate(map, update('ada', 'r', 1, { warnings: -4, blocks: Number.NaN }));
  assert.equal(sumLedgers(map).warnings, 0);
  assert.equal(realShare(sumLedgers(map)), null);
  for (let i = 0; i < MAX_LEDGERS + 10; i += 1) map = applyLedgerUpdate(map, update(`u${i}`, 'r', i, { warnings: 1 }));
  assert.equal(Object.keys(map).length, MAX_LEDGERS);
});
