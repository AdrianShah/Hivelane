/**
 * The room's brief on the dashboard (src/dashboard/briefReducer.ts):
 * brief_update frames folded newest-wins and cleaned for display.
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MAX_BRIEF_FIELD, applyBriefEvent, isLockedBrief, plainText } from '../../src/dashboard/briefReducer.ts';
import type { Brief, BriefUpdate } from '../../src/types.ts';

const T0 = 1_700_000_000;

function brief(fields: Partial<Brief> = {}): Brief {
  return {
    rev: 1,
    state: 'draft',
    title: 'Trip planner',
    goal: 'Plan a trip together',
    stack: '',
    constraints: '',
    out_of_scope: '',
    contracts: '',
    author: 'sam',
    updated_at: T0,
    ...fields,
  };
}

const update = (b: Brief | null): BriefUpdate => ({ type: 'brief_update', brief: b });

test('the newest brief wins and a stale one is ignored', () => {
  let held = applyBriefEvent(null, update(brief()));
  assert.equal(held?.state, 'draft');
  held = applyBriefEvent(held, update(brief({ state: 'live', updated_at: T0 + 10 })));
  assert.equal(held?.state, 'live');
  // A feed event queued before the dashboard joined arrives after its catch-up.
  assert.equal(applyBriefEvent(held, update(brief())), held);
  // The same moment is accepted: the catch-up repeats what is held.
  assert.equal(applyBriefEvent(held, update(brief({ state: 'paused', updated_at: T0 + 10 })))?.state, 'paused');
});

test('clearing removes it, and the next plan may start at revision 1 again', () => {
  const held = applyBriefEvent(null, update(brief({ rev: 7 })));
  assert.equal(applyBriefEvent(held, update(null)), null);
  assert.equal(applyBriefEvent(held, update(brief({ rev: 1, updated_at: T0 + 1 })))?.rev, 1);
});

test('a malformed frame leaves the brief alone, malformed fields read as empty', () => {
  const held = applyBriefEvent(null, update(brief()));
  assert.equal(applyBriefEvent(held, { type: 'brief_update' } as unknown as BriefUpdate), held);
  const odd = applyBriefEvent(
    null,
    update(brief({ goal: { html: 1 }, state: 'archived', updated_at: 'soon' } as unknown as Partial<Brief>)),
  );
  assert.equal(odd?.goal, '');
  assert.equal(odd?.state, 'draft');
  assert.equal(odd?.updated_at, 0);
});

test('text is bounded and loses control and direction characters, not its lines', () => {
  assert.equal(plainText('a\u0000b\u001b[31m\u202ec\r\nd\te', 100), 'ab[31mc\nd\te');
  assert.equal(plainText('👩‍💻 ships', 100), '👩‍💻 ships');
  // Never half of a surrogate pair at the cut.
  assert.equal(plainText('ab👋', 3), 'ab');
  assert.equal(plainText(undefined, 10), '');
  const long = applyBriefEvent(null, update(brief({ contracts: 'x'.repeat(MAX_BRIEF_FIELD + 50) })));
  assert.equal(long?.contracts.length, MAX_BRIEF_FIELD);
  // Markup stays the characters it is; the view renders it as text.
  assert.equal(plainText('<b onclick="x()">hi</b>', 100), '<b onclick="x()">hi</b>');
});

test('a brief is locked while its blob is unopened', () => {
  assert.equal(isLockedBrief(brief({ e2e: '3.abc' })), true);
  assert.equal(isLockedBrief(brief({ e2e: '' })), false);
  assert.equal(isLockedBrief(brief()), false);
});
