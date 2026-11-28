/**
 * Negotiation threads on the dashboard (src/dashboard/negotiationReducer.ts):
 * negotiation_update frames folded newest-wins, states as of now, the
 * Requests panel's order and labels. Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_TRACKED_THREADS,
  applyNegotiationEvent,
  threadActivity,
  threadHeadline,
  threadList,
  threadState,
} from '../../src/dashboard/negotiationReducer.ts';
import type { NegotiationThread } from '../../src/types.ts';

const T0 = 1_700_000_000;

function thread(id: string, fields: Partial<NegotiationThread> = {}): NegotiationThread {
  return {
    thread_id: id,
    file_path: 'net/client.py',
    symbols: ['connect'],
    from_user: 'ben',
    to_user: 'ana',
    text: 'add a timeout',
    state: 'open',
    created_at: T0,
    updated_at: T0,
    expires_at: T0 + 300,
    ...fields,
  };
}

const update = (t: NegotiationThread) => ({ type: 'negotiation_update' as const, thread: t });

test('newest snapshot wins and stale ones are ignored', () => {
  let state = applyNegotiationEvent({}, update(thread('a')));
  state = applyNegotiationEvent(state, update(thread('a', { state: 'answered', outcome: 'replied', updated_at: T0 + 5 })));
  state = applyNegotiationEvent(state, update(thread('a', { updated_at: T0 + 1 })));
  assert.equal(state.a.state, 'answered');
  assert.equal(applyNegotiationEvent(state, update(thread('__proto__'))), state);
});

test('the table is bounded, closed threads dropped first', () => {
  let state = applyNegotiationEvent({}, update(thread('keep')));
  for (let i = 0; i < MAX_TRACKED_THREADS; i += 1) {
    state = applyNegotiationEvent(state, update(thread(`c${i}`, { state: 'expired', updated_at: T0 + i })));
  }
  assert.equal(Object.keys(state).length, MAX_TRACKED_THREADS);
  assert.ok(state.keep);
});

test('states, order and labels', () => {
  assert.equal(threadState(thread('a'), T0 + 10), 'open');
  assert.equal(threadState(thread('a'), T0 + 301), 'expired');
  assert.equal(threadState(thread('a', { state: 'answered', outcome: 'yielded' }), T0), 'yielded');
  const list = threadList(
    { a: thread('a', { state: 'answered', updated_at: T0 + 9 }), b: thread('b', { updated_at: T0 + 1 }) },
    T0 + 10,
  );
  assert.deepEqual(list.map((t) => t.thread_id), ['b', 'a']);
  assert.equal(threadHeadline(thread('a', { symbols: ['connect', 'h:' + 'a'.repeat(32)] })), 'ben → ana · net/client.py (connect)');
  assert.equal(threadActivity(thread('a'), T0), 'ben asked ana about net/client.py');
  assert.equal(
    threadActivity(thread('a', { state: 'answered', outcome: 'yielded' }), T0),
    'ana yielded net/client.py to ben',
  );
  assert.equal(threadActivity(thread('a', { state: 'undelivered' }), T0), "ben's request to ana was not delivered");
});
