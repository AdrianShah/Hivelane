/**
 * What the Conflicts page lists (src/dashboard/disputes.ts): nothing that waits
 * for a decision may hide behind something else on the same file.
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { contestedFiles, disputes } from '../../src/dashboard/disputes.ts';
import type { HeldEdit } from '../../src/v3/model.ts';
import { conflict } from './fixtures.ts';

const T0 = 1_700_000_000;

function hold(user: string, others: string[], timestamp: number, file = 'a.ts', queue_position = 0): HeldEdit {
  return {
    decision_id: `d-${user}`,
    user_id: user,
    file_path: file,
    others,
    timestamp,
    queue_position,
    reason: `${others.join(' and ')} is editing ${file}`,
  };
}

test('two edits held on one file are both listed, newest first', () => {
  const list = disputes({ held: [hold('cy', ['ada'], T0 + 5, 'a.ts', 2), hold('ben', ['ada'], T0, 'a.ts', 1)], conflicts: [] });
  assert.deepEqual(list.map((d) => [d.held?.user_id, d.users]), [
    ['cy', ['cy', 'ada']],
    ['ben', ['ben', 'ada']],
  ]);
  assert.equal(new Set(list.map((d) => d.key)).size, 2, 'React needs a key of its own for each');
  assert.equal(contestedFiles(list), 1, 'still one file');
});

test('an alert about a held edit belongs to that hold', () => {
  const alert = conflict(['ada', 'ben'], T0, 'a.ts');
  const list = disputes({ held: [hold('cy', ['ada'], T0 + 5), hold('ben', ['ada'], T0)], conflicts: [alert] });
  assert.deepEqual(list.map((d) => [d.held?.user_id, d.alerts]), [
    ['cy', []],
    ['ben', [alert]],
  ]);
});

test('a hold keeps the alerts with everyone it waits for', () => {
  const alerts = [conflict(['ada', 'cy'], T0, 'a.ts'), conflict(['cy', 'ben'], T0, 'a.ts')];
  const [only, ...rest] = disputes({ held: [hold('cy', ['ada', 'ben'], T0)], conflicts: alerts });
  assert.deepEqual(only.alerts, alerts);
  assert.deepEqual(rest, []);
});

test('other people who overlap on a held file are listed too', () => {
  const list = disputes({
    held: [hold('ben', ['ada'], T0)],
    conflicts: [conflict(['ada', 'cy'], T0 + 9, 'a.ts')],
  });
  assert.deepEqual(list.map((d) => [d.verdict, d.users]), [
    ['held', ['ben', 'ada']],
    ['overlapping', ['ada', 'cy']],
  ]);
});

test('each pair that overlaps on a file is listed', () => {
  const list = disputes({
    held: [],
    conflicts: [conflict(['ada', 'ben'], T0, 'a.ts'), conflict(['ada', 'cy'], T0 + 1, 'a.ts'), conflict(['ada', 'ben'], T0 + 2, 'b.ts')],
  });
  assert.deepEqual(list.map((d) => [d.file_path, d.users]), [
    ['b.ts', ['ada', 'ben']],
    ['a.ts', ['ada', 'cy']],
    ['a.ts', ['ada', 'ben']],
  ]);
  assert.equal(contestedFiles(list), 2);
});
