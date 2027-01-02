/**
 * The relay's names for displayed files (src/dashboard/relayPaths.ts).
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { RelayPaths } from '../../src/dashboard/relayPaths.ts';
import { activity, decision } from './fixtures.ts';

const T0 = 1_700_000_000;

test('an e2e room: a displayed path leads back to the hash and its repo', () => {
  const paths = new RelayPaths();
  paths.note(decision('ada', T0, 'h:1', 'block', { repo_id: 'r1' }), decision('ada', T0, 'src/a.ts', 'block'));
  paths.note(activity('ada', T0, ['h:2', 'h:3'], { repo_id: 'r2' }), activity('ada', T0, ['src/b.ts', 'src/c.ts']));
  assert.equal(paths.relayPath('src/a.ts'), 'h:1');
  assert.equal(paths.repoOf('h:1'), 'r1');
  assert.equal(paths.relayPath('src/c.ts'), 'h:3');
  assert.deepEqual(paths.repoIds(), ['r1', 'r2', 'r2']);
  assert.equal(paths.relayPath('never/seen.ts'), 'never/seen.ts');
  assert.equal(paths.repoOf('never/seen.ts'), '');
});

test('a later frame without a repo does not forget the one known; only so many are kept', () => {
  const paths = new RelayPaths();
  const plain = decision('ada', T0, 'a.ts', 'warn');
  paths.note({ ...plain, repo_id: 'r1' }, plain);
  paths.note(plain, plain);
  assert.equal(paths.repoOf('a.ts'), 'r1');
  for (let i = 0; i < 500; i++) paths.note(decision('ada', T0, `f${i}`, 'warn'), decision('ada', T0, `f${i}`, 'warn'));
  assert.equal(paths.repoOf('a.ts'), '', 'the oldest goes first');
  paths.clear();
  assert.deepEqual(paths.repoIds(), []);
});
