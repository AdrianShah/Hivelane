/**
 * Merge order advice on the dashboard (src/dashboard/mergeOrder.ts): request
 * ids, which answers are ours, hash reveal through the decoder's lookups,
 * which plans get a panel and the rows it shows.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  decodeMergeOrder,
  isOurAnswer,
  mergeOrderRequest,
  mergeRows,
  orderedPlans,
  revealMergeOrder,
} from '../../src/dashboard/mergeOrder.ts';
import type { MergeOrder } from '../../src/types.ts';

const H_PATH = `h:${'a'.repeat(32)}`;
const H_SYM = `h:${'b'.repeat(32)}`;
const H_BRANCH = `h:${'c'.repeat(32)}`;

const ORDER: MergeOrder = {
  type: 'merge_order',
  request_id: 'dash-mo-x-1',
  plans: [
    {
      repo_id: 'r',
      summary: `Land ada's branch first; raj then rebases over ${H_PATH} (${H_SYM}).`,
      steps: [
        { user_id: 'ada', branch: H_BRANCH, group: 0, reason: 'Land first: raj then rebases onto it.', e2e: '3.blob' },
        { user_id: 'raj', branch: 'feat/raj', group: 0, rebase_onto: ['ada'], reason: `Then rebase onto ada in ${H_PATH}, and land.` },
        { user_id: 'lin', group: -1, online: false, reason: 'Overlaps nobody.' },
      ],
      pairs: [{ a: 'ada', b: 'raj', files: [{ path: H_PATH, scope: 'symbol', symbols: [H_SYM] }] }],
    },
  ],
};

const NAMES = new Map([
  [H_PATH, 'server/room.py'],
  [H_SYM, 'Room.check_edit'],
  [H_BRANCH, 'feat/ada'],
]);
const name = (v: string) => NAMES.get(v) ?? (v.startsWith('h:') ? `🔒 ${v.slice(2, 8)}` : v);
const text = (v: string) => v.replace(/h:[0-9a-f]{32}/g, name);

test('requests carry a dashboard id and only those answers are ours', () => {
  const a = mergeOrderRequest();
  const b = mergeOrderRequest('repo');
  assert.equal(a.type, 'merge_order_request');
  assert.ok(a.request_id?.startsWith('dash-mo-'));
  assert.notEqual(a.request_id, b.request_id);
  assert.equal(b.repo_id, 'repo');
  assert.ok(isOurAnswer(ORDER));
  assert.ok(!isOurAnswer({ ...ORDER, request_id: 'daemon-1' }));
});

test('reveal names every hash it knows and drops the blobs', () => {
  const out = revealMergeOrder(ORDER, name, text);
  const plan = out.plans![0];
  assert.equal(plan.summary, "Land ada's branch first; raj then rebases over server/room.py (Room.check_edit).");
  assert.equal(plan.steps![0].branch, 'feat/ada');
  assert.equal(plan.steps![0].e2e, '');
  assert.equal(plan.steps![1].reason, 'Then rebase onto ada in server/room.py, and land.');
  assert.deepEqual(plan.pairs![0].files![0].symbols, ['Room.check_edit']);
  // Without the key: placeholders, never raw hashes in the sentence.
  const locked = revealMergeOrder(ORDER, (v) => (v.startsWith('h:') ? `🔒 ${v.slice(2, 8)}` : v), (v) =>
    v.replace(/h:[0-9a-f]{32}/g, (t) => `🔒 ${t.slice(2, 8)}`),
  );
  assert.ok(!locked.plans![0].summary!.includes('h:'));
});

test('decodeMergeOrder opens each step blob before naming', async () => {
  const opened: unknown[] = [];
  const out = await decodeMergeOrder(ORDER, {
    learnFrom: async (blobs) => {
      opened.push(...blobs);
    },
    name,
    text,
  });
  assert.deepEqual(opened, ['3.blob', undefined, undefined]);
  assert.equal(out.plans![0].steps![0].branch, 'feat/ada');
});

test('only plans with something to order get a panel', () => {
  assert.deepEqual(orderedPlans(null), []);
  assert.deepEqual(orderedPlans({ ...ORDER, reason: 'rate_limited' }), []);
  const loose: MergeOrder = { type: 'merge_order', plans: [{ steps: [{ user_id: 'a', group: -1 }] }] };
  assert.deepEqual(orderedPlans(loose), []);
  assert.equal(orderedPlans(ORDER).length, 1);
});

test('rows number the ordered steps and leave the rest for any time', () => {
  const rows = mergeRows(ORDER.plans![0]);
  assert.deepEqual(
    rows.map((r) => [r.place, r.userId, r.online]),
    [
      [1, 'ada', true],
      [2, 'raj', true],
      [null, 'lin', false],
    ],
  );
  assert.deepEqual(rows[1].rebaseOnto, ['ada']);
});
