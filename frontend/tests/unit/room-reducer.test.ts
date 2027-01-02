/**
 * The room as the dashboard holds it (src/dashboard/roomReducer.ts, with the
 * lane upkeep in liveLanes.ts): what each frame changes, what a reconnect
 * keeps, and that frames which change nothing do not cause a render.
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRoomState, reduceRoom, type RoomAction, type RoomState } from '../../src/dashboard/roomReducer.ts';
import type { FeedEvent } from '../../src/types.ts';
import { activity, conflict, decision, intent, plan } from './fixtures.ts';

const T0 = 1_700_000_000;

/** Both clocks `seconds` after T0; the relay's and this browser's agree. */
function at(seconds: number) {
  return { relaySeconds: T0 + seconds, localMs: (T0 + seconds) * 1000 };
}

function event(item: FeedEvent, { live = true, seconds = 0 } = {}): RoomAction {
  return { type: 'event', event: item, live, clock: at(seconds) };
}

function run(actions: RoomAction[], from: RoomState = createRoomState()): RoomState {
  return actions.reduce(reduceRoom, from);
}

const joined = (user_id: string, extra: object = {}) => ({ type: 'user_joined', user_id, ...extra }) as FeedEvent;
const left = (user_id: string) => ({ type: 'user_left', user_id }) as FeedEvent;

test('joining: a new lane, announced only when it is news', () => {
  const caughtUp = run([event(joined('ada', { agent: 'cursor', worktree: 'wt' }), { live: false })]);
  assert.equal(caughtUp.users.ada.agent, 'cursor');
  assert.equal(caughtUp.users.ada.worktree, 'wt');
  assert.equal(caughtUp.users.ada.offlineSince, null);
  assert.deepEqual(caughtUp.activity, [], 'the catch-up roster is not activity');

  const live = run([event(joined('ben'))], caughtUp);
  assert.deepEqual(live.activity.map((a) => a.text), ['ben joined']);
  assert.equal(live.activity[0].timestamp, T0);
});

test('leaving greys the lane out and clears its alerts; rejoining restores its history', () => {
  let state = run([
    event(joined('ada', { agent: 'cursor' })),
    event(joined('ben')),
    event(activity('ada', T0, ['a.ts'], { agent: 'cursor' })),
    event(conflict(['ada', 'ben'], T0, 'a.ts')),
    event(left('ada'), { seconds: 5 }),
  ]);
  assert.equal(state.users.ada.offlineSince, (T0 + 5) * 1000);
  assert.deepEqual(state.conflicts, []);
  assert.equal(state.conflictHistory.length, 1, 'the Conflicts view still lists it');

  state = run([event(left('ada'), { seconds: 9 })], state);
  assert.equal(state.users.ada.offlineSince, (T0 + 5) * 1000, 'left once');

  state = run([event(joined('ada'))], state);
  assert.equal(state.users.ada.offlineSince, null);
  assert.equal(state.users.ada.agent, 'cursor', 'an announcement without an agent keeps the known one');
  assert.equal(state.users.ada.changes.length, 1);
});

test('roster: whoever the relay did not announce again left while the socket was down', () => {
  const before = run([
    event(joined('ada')),
    event(joined('ben')),
    event(joined('cy')),
    event(conflict(['ada', 'ben'], T0, 'a.ts')),
    event(conflict(['ada', 'cy'], T0, 'b.ts')),
  ]);
  const after = run([{ type: 'roster', present: new Set(['ada', 'cy']), clock: at(60) }], before);
  assert.equal(after.users.ben.offlineSince, (T0 + 60) * 1000);
  assert.equal(after.users.ada, before.users.ada);
  assert.deepEqual(after.conflicts.map((c) => c.file_path), ['b.ts']);
  const again = run([{ type: 'roster', present: new Set(['ada', 'cy']), clock: at(90) }], after);
  assert.equal(again, after, 'a full roster changes nothing');
});

test('a reconnect that replays the same frames leaves the room as it was', () => {
  const task = { type: 'task_update', task: { task_id: 't1', title: 'x', status: 'open', updated_at: T0 } } as never;
  const catchUp = [
    event(joined('ada', { agent: 'claude-code' }), { live: false }),
    event(intent('ada', T0, 'fix it'), { live: false }),
    event(plan('ada', T0, ['a.ts']), { live: false }),
    event(activity('ada', T0, ['a.ts']), { live: false }),
    event(decision('ada', T0, 'a.ts', 'block'), { live: false }),
    event(conflict(['ada', 'ben'], T0, 'a.ts'), { live: false }),
    event(task, { live: false }),
  ];
  const once = run(catchUp);
  assert.deepEqual(run(catchUp, once), once);
  assert.equal(once.conflicts.length, 1);
  assert.equal(once.users.ada.decisions.length, 1);
});

test('the catch-up drops a plan that was cleared while the socket was down', () => {
  const brief = { type: 'brief_update', brief: { rev: 1, state: 'live', updated_at: T0, title: 'Ship it' } } as never;
  const state = run([event(brief)]);
  assert.equal(state.brief?.title, 'Ship it');
  assert.equal(run([{ type: 'catch_up' }], state).brief, null);
});

test('conflicts: newest first, one per file and pair, expired ones only clear', () => {
  const state = run([
    event(conflict(['ada', 'ben'], T0, 'a.ts')),
    event(conflict(['ada', 'cy'], T0 + 5, 'a.ts')),
    event(conflict(['ben', 'ada'], T0 + 9, 'a.ts')),
  ]);
  assert.deepEqual(state.conflicts.map((c) => c.timestamp), [T0 + 9, T0 + 5]);
  const late = run([event(conflict(['ada', 'cy'], T0 + 6, 'a.ts'), { seconds: 200 })], state);
  assert.deepEqual(late.conflicts.map((c) => c.timestamp), [T0 + 9], 'too old to show, but it replaces the earlier one');
  const settled = run([event(conflict(['ada', 'ben'], T0 + 10, 'a.ts', 'independent'))], state);
  assert.equal(settled.conflicts.length, 1);
  assert.equal(settled.conflictHistory.length, 2, 'an all-clear is not a conflict');
});

test('pruning: alerts and decisions after 120 s, plans at their expiry, gone lanes after 10 min', () => {
  const state = run([
    event(joined('ada')),
    event(joined('ben')),
    event(decision('ada', T0, 'a.ts', 'warn')),
    event(plan('ada', T0, ['a.ts'], 300)),
    event(conflict(['ada', 'ben'], T0, 'a.ts')),
    event(left('cy')),
    event(joined('cy')),
    event(left('cy')),
  ]);
  const prune = (seconds: number, from = state) => run([{ type: 'prune', clock: at(seconds) }], from);
  assert.equal(prune(120), state, 'nothing due: the same object, so no render');
  const later = prune(121);
  assert.deepEqual(later.conflicts, []);
  assert.deepEqual(later.users.ada.decisions, []);
  assert.ok(later.users.ada.plan);
  assert.equal(later.users.ben, state.users.ben);
  assert.equal(prune(301).users.ada.plan, null);
  assert.ok(prune(600).users.cy);
  assert.equal(prune(601).users.cy, undefined);
});

test('unpushed work of someone who is offline opens a greyed-out lane, an empty report opens none', () => {
  const report = (files: object[], online?: boolean) =>
    ({ type: 'pending_update', user_id: 'ada', repo_id: 'r', files, online, timestamp: T0 }) as never;
  const empty = run([]);
  assert.equal(run([event(report([]))], empty), empty);
  assert.equal(run([event(report([{ path: 'a.ts' }], false))]).users.ada.offlineSince, T0 * 1000);
  assert.equal(run([event(report([{ path: 'a.ts' }]))]).users.ada.offlineSince, null);
});

test('decisions: scopes are kept, a repeat changes nothing about them', () => {
  const state = run([event(decision('ada', T0, 'a.ts', 'warn', { scope: 'symbol' }))]);
  const [id] = Object.keys(state.decisionScopes);
  assert.equal(state.decisionScopes[id], 'symbol');
  const again = run([event(decision('ada', T0, 'a.ts', 'warn', { scope: 'symbol' }))], state);
  assert.equal(again.decisionScopes, state.decisionScopes);
});

test('the bookkeeping is bounded', () => {
  let state = createRoomState();
  for (let i = 0; i < 510; i++) {
    state = run([event(decision('ada', T0 + i, 'a.ts', 'warn')), { type: 'vote', decisionId: `v${i}`, vote: 'useful' }], state);
    state = run([event(joined(`u${i}`)), event(conflict(['ada', `u${i}`], T0, 'a.ts'))], state);
  }
  assert.equal(Object.keys(state.decisionScopes).length, 500);
  assert.equal(Object.keys(state.myVotes).length, 500);
  assert.ok(state.myVotes.v509 && !state.myVotes.v0, 'the newest are kept');
  assert.equal(state.activity.length, 40);
  assert.equal(state.conflictHistory.length, 20);
});

test('owner actions: released holds, a new order and pings reach the lanes and the rail', () => {
  const state = run([
    event({ type: 'hold_released', user_id: 'ada', file_path: 'a.ts', timestamp: T0 + 1 } as never),
    event({ type: 'queue_reordered', first_user_id: 'ben', waiting: ['ada', 'cy'], file_path: 'a.ts', timestamp: T0 + 2 } as never),
    event({ type: 'nudged', user_id: 'cy', delivered: false, text: 'call me', timestamp: T0 + 3 } as never),
    { type: 'released', userId: 'dee', clock: at(4) },
  ]);
  assert.deepEqual(state.releasedAt, { ada: T0 + 1, ben: T0 + 2, dee: T0 + 4 });
  assert.deepEqual(state.queuedAt, { ada: T0 + 2, cy: T0 + 2 });
  assert.deepEqual(state.activity.map((a) => a.text), [
    'cy was pinged (not connected): call me',
    'ben goes first on a.ts; ada, cy waits',
    "ada's hold on a.ts was released",
  ]);
});

/** A question from ben to ada, as the relay sends it live and again in every catch-up. */
const asked = (id: string, updated_at: number, extra: object = {}) =>
  ({
    type: 'negotiation_update',
    thread: {
      thread_id: id,
      from_user: 'ben',
      to_user: 'ada',
      file_path: `${id}.ts`,
      state: 'open',
      updated_at,
      expires_at: updated_at + 600,
      ...extra,
    },
  }) as never;

test('a reconnect repeats nothing in the activity list and adds what was missed', () => {
  const before = run([event(asked('a', T0)), event(joined('cy'), { seconds: 30 })]);
  const texts = ['cy joined', 'ben asked ada about a.ts'];
  assert.deepEqual(before.activity.map((a) => a.text), texts);

  const replay = [event(asked('a', T0), { live: false, seconds: 60 })];
  const again = run([{ type: 'catch_up' }, ...replay, { type: 'catch_up' }, ...replay], before);
  assert.deepEqual(again.activity.map((a) => a.text), texts);
  assert.equal(new Set(again.activity.map((a) => a.id)).size, again.activity.length);

  const missed = run([event(asked('a', T0 + 40, { state: 'answered' }), { live: false, seconds: 60 })], again);
  assert.deepEqual(missed.activity.map((a) => a.text), ['ada answered ben about a.ts', ...texts]);
});

test('old requests from a catch-up do not push newer activity off the list', () => {
  const recent = run(Array.from({ length: 40 }, (_, i) => event(joined(`u${i}`), { seconds: 100 + i })));
  const old = Array.from({ length: 5 }, (_, i) => event(asked(`q${i}`, T0 + i), { live: false, seconds: 200 }));
  assert.deepEqual(run(old, recent).activity, recent.activity);
});

test('a frame without its payload, or of a kind this build does not know, is ignored', () => {
  const state = createRoomState();
  assert.equal(run([event({ type: 'negotiation_update' } as never)], state), state);
  assert.equal(run([event({ type: 'from_the_future' } as never)], state), state);
});

test('a finished connection leaves nothing behind but the running totals per member', () => {
  const state = run([
    event(joined('ada')),
    event(activity('ada', T0, ['a.ts'])),
    event(decision('ada', T0, 'a.ts', 'block')),
    event(conflict(['ada', 'ben'], T0, 'a.ts')),
    event({ type: 'room_settings', block_window_seconds: 60, warn_window_seconds: 300, timestamp: T0 } as never),
    event({ type: 'room_policy_update', require_approval: true } as never),
    event({ type: 'exploration_update', user_id: 'ada', stats: { notes: 2 } } as never),
    event({ type: 'outcome_ledger_update', user_id: 'ada', counts: { warnings: 1 }, timestamp: T0 } as never),
    { type: 'vote', decisionId: 'd', vote: 'noise' },
    { type: 'merge_order', order: { type: 'merge_order' } as never },
    { type: 'reset' },
  ]);
  const { explorationCounters, ledgers, ...rest } = state;
  const { explorationCounters: _e, ledgers: _l, ...blank } = createRoomState();
  assert.deepEqual(rest, blank);
  assert.equal(Object.keys(explorationCounters).length, 1);
  assert.equal(Object.keys(ledgers).length, 1);
});
