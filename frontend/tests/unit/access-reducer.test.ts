/**
 * How this dashboard stands with the relay and the room's owners
 * (src/dashboard/accessReducer.ts). Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAccessState, reduceAccess, type AccessAction, type AccessState } from '../../src/dashboard/accessReducer.ts';

const fresh = createAccessState({ isOwner: false, tabInvite: 'secret' });

function run(actions: AccessAction[], from: AccessState = fresh): AccessState {
  return actions.reduce(reduceAccess, from);
}

const request = (id: string) => ({ type: 'join_request', request: { type: 'join_request', request_id: id } as never }) as const;

test('waiting for approval: the relay’s words show until an owner lets it in', () => {
  const waiting = run([{ type: 'pending', notice: 'an owner has to approve' }]);
  assert.equal(waiting.status, 'pending');
  assert.equal(waiting.accessNotice, 'an owner has to approve');
  const inside = run([{ type: 'approved' }], waiting);
  assert.equal(inside.status, 'connected');
  assert.equal(inside.accessNotice, null);
});

test('refused: a close without words keeps the ones already shown', () => {
  const refused = run([{ type: 'refused', notice: 'an owner said no' }, { type: 'refused' }]);
  assert.equal(refused.status, 'refused');
  assert.equal(refused.accessNotice, 'an owner said no');
});

test('join requests: one row per request, gone once decided or on a new connection', () => {
  const two = run([request('a'), request('b')]);
  assert.equal(run([request('a')], two), two);
  assert.deepEqual(run([{ type: 'join_resolved', requestId: 'a' }], two).joinRequests.map((r) => r.request_id), ['b']);
  assert.deepEqual(run([{ type: 'connecting' }], two).joinRequests, []);
});

test('removed by an owner: the invite secret is dropped, a repeat status causes no render', () => {
  assert.equal(run([{ type: 'revoked' }]).tabInvite, null);
  const connected = run([{ type: 'connected' }]);
  assert.equal(run([{ type: 'connected' }], connected), connected);
});

test('reset: nothing of this connection is left, credentials are read again', () => {
  const used = run([
    { type: 'connected' },
    request('a'),
    { type: 'room_access', access: { type: 'room_access', invite_secret: 's' } as never },
    { type: 'e2e', state: 'bad-key' },
  ]);
  const next = { isOwner: true, tabInvite: null };
  assert.deepEqual(run([{ type: 'reset', credentials: next }], used), createAccessState(next));
});
